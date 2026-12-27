#!/usr/bin/env python3
"""detect_and_label_clusters.py — every step from the Girvan-Newman runs to
the final cluster labels, for the with-seed and the no-seed graph, in one
program:

    gn -> cut -> representatives -> labels -> check -> groups -> layout

  gn               Girvan-Newman, one edge per round, checkpointed after every
                   round, run until no edges are left (02 replays the removal
                   order past the cut for its subclusters).
  cut              The partition one round before the first removal that
                   leaves a work with no edges (the working partition).
  representatives  Up to 10 titled works per cluster of 3 or more works, by
                   within-cluster degree, with the hub rule.
  layout           ForceAtlas2 positions for every work, with citations inside a
                   cluster pulling layout_pull times harder than those between
                   clusters; 02 draws the cluster map from them.
  labels           The model labels the clusters in batches of 10; a failed
                   batch is split, a lone leftover cluster gets its own
                   request, and clusters still missing get up to 3 more passes.
  check            One duplicate-label pass: for each flagged pair, in pair
                   order, the model says whether a reader can tell the two
                   clusters apart from their labels; a pair answered "no" gets
                   two new labels.
  groups           Once 02 has written each cluster's group to
                   labels/cluster_groups.csv, the model names every group from
                   the labels of all its clusters, listed by works; a name
                   covering too little of its group's works is rewritten, and
                   the names then go through the same check as the cluster labels.

A step runs only when its output is missing or older than one of its inputs,
so the program can be run again at any time and picks up where it stopped.
Every output is written under a temporary name and renamed when complete.
labels, check and groups send their requests to the llama.cpp servers already
running, the containers that match llama_servers in the config; the program never stops
or starts them.

Run from analysis/gn_analysis, inside one tmux session (gn takes about 26 h):

    python detect_and_label_clusters.py            every step that is missing or out of date
    python detect_and_label_clusters.py labels     that step and every step after it, even if up to date
    python detect_and_label_clusters.py --dry-run  each step as run or skip, with the reason; runs nothing
    python detect_and_label_clusters.py --test     cut to check on the 3 largest clusters, in results/test/, on 2 llama servers

Log: results/detect_and_label_clusters.log
Needs: igraph and requests (pip install igraph requests).

The Girvan-Newman and cut steps reproduce run_gn_analysis.R and
generate_multi_cut_communities.R exactly: the graph is built with R's vertex
order (every source, then every target, first appearance), collapsed to
undirected, and each round removes the first edge with the highest
betweenness. The representatives, labelling and check functions below are
copied unchanged from select_representatives.py, label_clusters.py and
resolve_duplicate_labels.py, with these fixes: requests spread over every
GPU, a lone leftover cluster gets its own request, straight double quotes in
titles become single quotes before the model sees them, renames get 1,000
tokens and up to 3 tries, and no step writes over its own input.
"""

import argparse
import csv
import fcntl
import json
import math
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

import igraph
import requests

# ===================== settings =====================
# Project and server settings come from the gn_analysis section of
# CitationAnalysis/config.yaml, or of config.example.yaml when config.yaml has
# none. Paths in it are relative to the repository root.

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
RESULTS = HERE / "results"


def load_settings():
    for name in ("config.yaml", "config.example.yaml"):
        path = ROOT / "CitationAnalysis" / name
        if path.exists():
            section = (yaml.safe_load(open(path, encoding="utf-8")) or {}).get("gn_analysis")
            if section:
                return section, path
    sys.exit("no gn_analysis section in CitationAnalysis/config.yaml or config.example.yaml")


CFG, CONFIG_FILE = load_settings()
GRAPHS = {name: ROOT / path for name, path in CFG["graphs"].items()}
TITLES_FORMAT = CFG.get("titles_format", "bibvik_json")
TITLES = ROOT / CFG["titles"]
FULL_EDGELIST = ROOT / CFG["full_edgelist"]
CORPUS = CFG["corpus"]
GENERIC_LABELS = CFG["generic_labels"]
LLAMA_SERVERS = CFG["llama_servers"]
MODEL = ""  # the model the llama servers serve; find_servers() reads it from them
TOP_N = int(CFG["top_n"])
HUB_RATIO = float(CFG["hub_ratio"])
MIN_SIZE = int(CFG["min_size"])
BATCH_SIZE = int(CFG["batch_size"])
LABEL_PASSES = int(CFG["label_passes"])      # passes for clusters still without a label, after the first
RENAME_TRIES = int(CFG["rename_tries"])
GROUP_MIN_COVERAGE = float(CFG.get("group_min_coverage", 0.6))  # a group name covering less is rewritten
LAYOUT_PULL = float(CFG.get("layout_pull", 10))            # how much harder a citation inside a cluster pulls
LAYOUT_ITERATIONS = int(CFG.get("layout_iterations", 1000))
TEMPERATURE = float(CFG.get("temperature", 0))  # 0: the model always takes its most likely word, so a rerun gives the same answer
# A retry after a failed answer samples at this temperature with the try number as seed: at
# temperature 0 a retry would repeat the failed answer, and the fixed seed keeps reruns identical.
RETRY_TEMPERATURE = float(CFG.get("retry_temperature", 0.3))


def try_temperature(attempt):
    return (TEMPERATURE, None) if attempt == 0 else (RETRY_TEMPERATURE, attempt)
LABEL_TIMEOUT, LABEL_NUM_CTX, LABEL_NUM_PREDICT = 1800, 32768, 16384
# The llama servers set their context size at launch, so NUM_CTX only documents what
# the requests need; a request longer than the servers' context fails and is retried.
CHECK_TIMEOUT, CHECK_NUM_CTX, CHECK_NUM_PREDICT = 300, LABEL_NUM_CTX, 1000
STEPS = ["gn", "cut", "representatives", "layout", "labels", "check", "groups"]

# ===================== logging =====================

_who = threading.local()
_log_lock = threading.Lock()
_log_file = None
_graph_default = ""


class Tee:
    """Every line printed anywhere goes to the terminal and the log, with a
    timestamp and the graph it belongs to."""
    def __init__(self, stream):
        self.stream = stream
        self.buf = ""

    def write(self, text):
        self.buf += text
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            who = getattr(_who, "graph", _graph_default)
            out = f"[{time.strftime('%F %T')}] {who + ': ' if who else ''}{line}\n"
            with _log_lock:
                self.stream.write(out); self.stream.flush()
                if _log_file:
                    _log_file.write(out); _log_file.flush()

    def flush(self):
        pass


def say(msg):
    print(msg, flush=True)


# ===================== files =====================

def up_to_date(outputs, inputs):
    """Every output exists and is newer than every input."""
    outputs, inputs = [Path(p) for p in outputs], [Path(p) for p in inputs]
    if not all(p.exists() for p in outputs):
        return False
    oldest = min(p.stat().st_mtime for p in outputs)
    return all(not p.exists() or oldest > p.stat().st_mtime for p in inputs)


def write_csv_atomic(path, fieldnames, rows, r_style=False):
    """Writes under a temporary name and renames when complete. r_style quotes
    strings and the header the way R's write.csv does."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        if r_style:
            w = csv.writer(f, quoting=csv.QUOTE_NONNUMERIC, lineterminator="\n")
            w.writerow(fieldnames)
            for r in rows:
                w.writerow([r[k] for k in fieldnames])
        else:
            w = csv.DictWriter(f, fieldnames=fieldnames)
            w.writeheader()
            w.writerows(rows)
    os.replace(tmp, path)


def read_edges(path):
    with open(path, "r", encoding="utf-8", newline="") as f:
        return [(r["source"], r["target"]) for r in csv.DictReader(f)]


def r_graph(edges):
    """The undirected graph exactly as R builds it: graph_from_data_frame
    names the vertices unique(c(source, target)), then as.undirected(mode =
    "collapse"). Vertex order decides edge order, and edge order decides
    which edge wins a tie in betweenness."""
    names = list(dict.fromkeys([s for s, _ in edges] + [t for _, t in edges]))
    index = {n: i for i, n in enumerate(names)}
    g = igraph.Graph(n=len(names), edges=[(index[s], index[t]) for s, t in edges], directed=True)
    g.vs["name"] = names
    g.to_undirected(mode="collapse")
    return g


def cut_file(d):
    """The graph's cut.csv, or None before `cut` has run."""
    f = Path(d, "cut.csv")
    return f if f.exists() else None


# ===================== gn (from run_gn_analysis.R) =====================

def gn(graph, src_dir, out_dir, max_rounds=None):
    """Girvan-Newman, one edge per round, until no edges are left. Writes
    removal_log.csv and modularity_trace.csv one row per round. A stopped
    run resumes by replaying removal_log.csv against the edge list. A file
    named STOP in the run folder ends the run after the current round. At
    the end writes communities.csv (the partition at the round with the
    highest modularity) and final_edgelist.csv, and "Done." in run.log."""
    d = Path(out_dir); d.mkdir(parents=True, exist_ok=True)
    edges_file = GRAPHS[graph]
    log = d / "run.log"
    rlog, mtrace, stop = d / "removal_log.csv", d / "modularity_trace.csv", d / "STOP"

    def run_log(msg):
        with open(log, "a") as f:
            f.write(f"[{time.strftime('%F %T')}] {msg}\n")
        say(msg)

    g = r_graph(read_edges(edges_file))
    names = g.vs["name"]
    done = 0
    if rlog.exists() and mtrace.exists():
        removed = list(csv.reader(open(rlog, encoding="utf-8")))[1:]
        trace = list(csv.reader(open(mtrace, encoding="utf-8")))[1:]
        done = min(len(removed), len(trace))  # a crash between the two writes leaves one row extra
        for frm, to in ((r[1], r[2]) for r in removed[:done]):
            g.delete_edges(g.get_eid(frm, to, directed=False))
    if done:
        with open(rlog, "w") as f:
            f.write('"round","from","to"\n' + "".join(f'{r[0]},"{r[1]}","{r[2]}"\n' for r in removed[:done]))
        with open(mtrace, "w") as f:
            f.write('"round","edges_removed","n_components","modularity"\n' + "".join(",".join(r) + "\n" for r in trace[:done]))
        run_log(f"Girvan-Newman resuming at round {done}, {g.ecount()} edges left")
    else:
        run_log(f"Girvan-Newman starting: {g.vcount()} nodes, {g.ecount()} edges")
        with open(rlog, "w") as f:
            f.write('"round","from","to"\n')
        with open(mtrace, "w") as f:
            f.write('"round","edges_removed","n_components","modularity"\n')
    rnd = done
    while g.ecount() > 0 and (max_rounds is None or rnd < max_rounds):
        t0 = time.time()
        eb = g.edge_betweenness(directed=False)
        i = max(range(len(eb)), key=eb.__getitem__)  # first edge with the highest value, as R's which.max
        a, b = g.es[i].tuple
        g.delete_edges(i)
        rnd += 1
        comp = g.connected_components()
        mod = g.modularity(comp.membership) if g.ecount() > 0 else -math.inf
        if math.isnan(mod):
            mod = -math.inf
        with open(rlog, "a") as f:
            f.write(f'{rnd},"{names[a]}","{names[b]}"\n')
        with open(mtrace, "a") as f:
            f.write(f'{rnd},{rnd},{len(comp)},{mod if mod != -math.inf else "-Inf"}\n')
        if rnd % 25 == 0:
            run_log(f"round {rnd}: {len(comp)} components, {time.time() - t0:.1f}s this round, {g.ecount()} edges left")
        if stop.exists():
            stop.unlink()
            run_log(f"STOP file found: stopped after round {rnd}; run again to resume")
            return False
    if g.ecount() > 0:  # max_rounds reached (test only)
        return False
    # The best round is the first with the highest modularity, as in run_gn_analysis.R.
    trace = list(csv.reader(open(mtrace, encoding="utf-8")))[1:]
    mods = [-math.inf if r[3] in ("-Inf", "NaN") else float(r[3]) for r in trace]
    best_round = max(range(len(mods)), key=mods.__getitem__) + 1
    g0 = r_graph(read_edges(edges_file))
    for frm, to in ((r[1], r[2]) for r in list(csv.reader(open(rlog, encoding="utf-8")))[1:best_round + 1]):
        g0.delete_edges(g0.get_eid(frm, to, directed=False))
    membership = g0.connected_components().membership
    write_csv_atomic(d / "communities.csv", ["node_id", "community_id"],
                     [{"node_id": n, "community_id": m + 1} for n, m in zip(g0.vs["name"], membership)], r_style=True)
    write_csv_atomic(d / "final_edgelist.csv", ["source", "target"],
                     [{"source": s, "target": t} for s, t in read_edges(edges_file)], r_style=True)
    run_log(f"Girvan-Newman complete after {rnd} rounds; best modularity {mods[best_round - 1]:.4f} at round {best_round}")
    run_log("Done.")
    return True


# ===================== cut (from generate_multi_cut_communities.R) =====================

def cut(edges_file, removal_log, out_file):
    """Replays the removal log and stops at the first removal where either
    end of the edge has no other edge left; writes the components one round
    earlier to cut.csv, with that round in every row."""
    g = r_graph(read_edges(edges_file))
    with open(removal_log, "r", encoding="utf-8", newline="") as f:
        log = sorted(csv.DictReader(f), key=lambda r: int(r["round"]))
    cut_round = None
    for r in log:
        eid = g.get_eid(r["from"], r["to"], directed=False, error=False)
        if eid < 0:
            continue
        if min(g.degree([r["from"], r["to"]])) == 1:
            cut_round = int(r["round"]) - 1
            break
        g.delete_edges(eid)
    if cut_round is None:
        raise RuntimeError("the removal log never detaches a single work")
    if cut_round < 1:
        raise RuntimeError("the first removal already detaches a single work")
    comp = g.connected_components()
    sizes = comp.sizes()
    write_csv_atomic(out_file, ["node_id", "community_id", "round"],
                     [{"node_id": n, "community_id": m + 1, "round": cut_round}
                      for n, m in zip(g.vs["name"], comp.membership)], r_style=True)
    n_single = sum(1 for m in comp.membership if sizes[m] == 1)
    say(f"cut at round {cut_round}: {len(comp)} communities, {n_single} singletons, largest {max(sizes)}")
    return cut_round


# ===================== representatives (from select_representatives.py) =====================

def load_titles(bibliography_json: Path) -> dict[str, str]:
    with open(bibliography_json, "r", encoding="utf-8") as f:
        bib = json.load(f)
    titles = {}
    for key, entry in bib.items():
        if entry.get("_deleted"):
            continue
        title = (entry.get("title") or "").strip()
        if title:
            titles[key] = title
    return titles


def load_edges(edgelist_csv: Path) -> list[tuple[str, str]]:
    edges = []
    with open(edgelist_csv, "r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            edges.append((row["source"], row["target"]))
    return edges


def rank_by_within_cluster_degree(
    cluster_members: set[str], edges: list[tuple[str, str]],
) -> list[tuple[str, int]]:
    """For one cluster's member set, count each member's degree in the
    subgraph induced by ONLY that cluster's own members — an edge only
    counts if both its source and target are in this cluster. This is
    the citation-analysis link-strength ranking the paper's "Ranked"
    pipeline uses (their bibliographic-coupling version uses shared-
    reference weight; this project's clustering is direct citation, so
    within-cluster citation degree is the direct analogue). Returns
    (paper_id, degree) pairs sorted by degree descending."""
    degree: dict[str, int] = defaultdict(int)
    for member in cluster_members:
        degree[member] = 0
    for src, tgt in edges:
        if src in cluster_members and tgt in cluster_members:
            degree[src] += 1
            degree[tgt] += 1
    return sorted(degree.items(), key=lambda kv: kv[1], reverse=True)


def select_top_with_independence(
    cluster_members: set[str], edges: list[tuple[str, str]], top_n: int,
    hub_ratio_threshold: float = 5.0,
) -> list[tuple[str, int]]:
    """Pure top-N by within-cluster degree has a real failure mode,
    confirmed directly on this corpus: when one paper's degree massively
    dominates the rest (observed case: one paper at degree 86, every
    other paper in the same cluster at degree 1), most of the "top N"
    slots end up filled by that hub paper's own citation satellites —
    papers whose only meaningful edge in the subgraph is to the hub
    itself. The LLM then effectively reads the hub paper's title
    several times over in different phrasing and produces a label that
    restates it, rather than synthesizing genuinely independent
    structure within the cluster.

    Fix: after taking papers directly connected to the top-ranked hub
    (if a hub exists — rank-1's degree at least hub_ratio_threshold
    times rank-2's degree), fill remaining slots preferentially with
    the highest-degree papers that are NOT directly connected to that
    hub, so the LLM sees independent sub-structure within the cluster
    instead of only satellites of one paper. If no hub is detected
    (rank-1 isn't disproportionately dominant), this is equivalent to
    plain top-N by degree — the independence preference only activates
    when a real hub is present.

    Returns the same (paper_id, degree) format as
    rank_by_within_cluster_degree, in the order papers were selected
    (not necessarily strict degree order once independence-preference
    kicks in — the hub, if any, is still always first)."""
    ranked = rank_by_within_cluster_degree(cluster_members, edges)
    if len(ranked) <= top_n:
        return ranked

    top_id, top_degree = ranked[0]
    second_degree = ranked[1][1] if len(ranked) > 1 else 0
    is_hub_dominated = (
        top_degree > 0
        and second_degree > 0
        and (top_degree / second_degree) >= hub_ratio_threshold
    )
    if not is_hub_dominated:
        return ranked[:top_n]

    # Identify which papers are directly connected to the hub — these
    # are the ones most likely to just be restating the hub's own
    # framing in their own titles (the observed pattern: satellite
    # titles referencing the hub's own terminology).
    hub_neighbors: set[str] = set()
    for src, tgt in edges:
        if src == top_id and tgt in cluster_members:
            hub_neighbors.add(tgt)
        if tgt == top_id and src in cluster_members:
            hub_neighbors.add(src)

    independent = [(pid, deg) for pid, deg in ranked[1:] if pid not in hub_neighbors]
    satellites = [(pid, deg) for pid, deg in ranked[1:] if pid in hub_neighbors]

    # Hub first, then as many independent (non-satellite) papers as
    # available, then fill any remaining slots with satellites (by
    # degree) if independent papers alone don't fill top_n.
    selected = [(top_id, top_degree)]
    remaining = top_n - 1
    selected.extend(independent[:remaining])
    remaining -= len(independent[:remaining])
    if remaining > 0:
        selected.extend(satellites[:remaining])

    return selected


# ===================== labelling (from label_clusters.py) =====================

LABEL_PROMPT = """You are analyzing {n_clusters} clusters of academic paper titles from a citation graph. Each cluster's titles were grouped together by an automated clustering method based on semantic similarity, not by topic labels or any predefined taxonomy. All clusters below are from the same corpus, which is entirely about {corpus}.

## Clusters

{clusters_block}

## Task

Write a label and short description for EVERY cluster listed above. You can see all {n_clusters} clusters at once — use that. A label like {generic_labels} is true of nearly every cluster here and communicates nothing about any one of them; do not assign the same or a near-identical label to two different clusters. If you notice two clusters are genuinely about to get the same label, that is a signal to look harder at what actually distinguishes them — a specific method, material, site, region, time-slice, or theoretical angle — and sharpen both labels around that difference before finalizing either one.

For each cluster, work out its dominant axis first (the one specific thing that actually organizes its titles), then write a label built from that axis, not from the shared corpus-wide period or field. Titles in a real cluster usually share one such axis even when their surface topics vary.

For each cluster, before writing anything, first sort its titles into groups by what they're actually about — do this explicitly, not silently in your head. Do not start from the highest-degree title (the one listed first, with the highest citation count within its cluster) and build outward from its framing; that produces a label that restates one paper's title instead of synthesizing the cluster. Instead, read every title in the cluster once, then decide how many distinct groups the titles actually form: most clusters will turn out to be one real group with at most one or two genuine outliers, but do not assume that going in — some clusters genuinely split into two or three substantial groups of comparable size, and the sorting step is what reveals that, not an assumption made in advance. A title with a high citation count is informative (it tells you what the cluster's internal structure is organized around) but it does not get to define the theme by itself — the theme is defined by which group has the most titles, checked after sorting, not by which title has the highest degree.

Once sorted: the largest group's shared topic is the primary label and description. A second group becomes secondary_label/secondary_description ONLY if it has at least 3 titles — a group of 1 or 2 titles is not "several," it does not get promoted to a secondary theme, and it goes in unaccounted_titles instead, even if those 1-2 titles share a clear, nameable topic with each other. This is a hard numeric floor, not a judgment call: a two-title group that looks like a real theme is still too thin to report as secondary_label — note it in unaccounted_titles, where a reader can still see what those titles are about, without your description implying it's a substantial part of the cluster. If a title doesn't fit any group of 3 or more, it goes in unaccounted_titles. Do not describe an unaccounted title inside the primary or secondary description as a passing mention ("...and also touches on X") — either it belongs to a group of 3+ (primary or secondary) or it belongs in unaccounted_titles; there is no third, softer category.

Before finalizing a cluster's entry, count the titles across every group in "groups" and add the count of any single-title groups you folded into unaccounted_titles. That total must equal the number of titles given for that cluster. If it doesn't, you have dropped a title somewhere — go back through the cluster's title list one more time, find the one you missed, and add it to whichever group actually fits it (or its own group, if nothing fits). Do this count silently before responding; do not report the count itself, just make sure it is correct before the JSON is finalized.

Respond with one JSON object per line — NOT a single JSON object wrapping every cluster, and NOT a JSON array. Each line is a complete, independent, self-contained JSON object for exactly one cluster, including that cluster's own ID:
{{"community_id": "<cluster_id, as given in the input, as a string>", "groups": [{{"theme": "<short phrase for what this group of titles shares>", "titles": ["<exact title text of every title sorted into this group>"]}}, ...], "label": "<a short phrase, 2-6 words, built from the LARGEST group in \"groups\">", "description": "<1-3 sentences naming the axis and explaining how the largest group's titles relate to it>", "secondary_label": "<optional — a second short phrase, ONLY if a second group in \"groups\" is substantial (several titles); otherwise empty string>", "secondary_description": "<optional — 1-3 sentences for the second group; otherwise empty string>", "unaccounted_titles": ["<exact title text of every title that ended up in its own single-member group — these should match the titles NOT covered by \"label\" or \"secondary_label\"; empty list only if every title sorted into the primary or secondary group>"]}}

Each line must be valid, complete JSON on its own — a reader should be able to parse line 1 successfully even if every line after it were missing. Do not add a trailing comma, a wrapping array bracket, or any separator between lines other than a single newline. Write one complete line per cluster, finish that line fully before starting the next, and do not begin a new cluster's line until the previous one is completely finished and valid.

Some titles contain a double-quote character as part of the title itself (for example, a title that quotes another work's name, or is itself a quoted phrase within a longer citation). When copying such a title into a JSON string, escape every internal double-quote as \\" so the string stays syntactically valid — never copy a title's internal quote mark as a bare " inside a JSON string, since that breaks the string and everything after it in that line. This applies wherever exact title text is reproduced: in "titles" arrays, in "unaccounted_titles", and anywhere a title is quoted directly in "description" or "secondary_description".

The "groups" field is not optional scratch work — it is where the actual sorting happens, and label/description/secondary_label/secondary_description/unaccounted_titles must be a direct, checkable summary of what "groups" contains, not an independent judgment made separately from it. Every title given for a cluster must appear in exactly one group inside "groups".

Output one line per cluster ID given above, in any order. Respond ONLY with the JSON lines, one per cluster. No preamble, no markdown fences, no surrounding array or object, no blank lines between entries."""


def query_llm(
    base_url: str, model: str, prompt: str, temperature: float,
    timeout: int, num_ctx: int, num_predict: int, seed: int | None = None,
) -> str | None:
    """One request to a llama.cpp server's chat endpoint, streamed, so a long
    answer is read as it is written and a cut-off answer is caught. Thinking is
    off, and any <think> block that comes back anyway is removed."""
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
        "max_tokens": num_predict,
        "stream": True,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    if seed is not None:
        payload["seed"] = seed
    try:
        resp = requests.post(f"{base_url}/v1/chat/completions", json=payload, timeout=timeout, stream=True)
    except requests.RequestException as e:
        print(f"request failed: {e}", file=sys.stderr)
        return None
    if resp.status_code != 200:
        print(f"llama server returned status {resp.status_code}: {resp.text[:300]}", file=sys.stderr)
        return None

    chunks, finish = [], None
    try:
        for line in resp.iter_lines():
            if not line or not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                break
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                continue
            choice = (obj.get("choices") or [{}])[0]
            chunks.append((choice.get("delta") or {}).get("content") or "")
            if choice.get("finish_reason"):
                finish = choice["finish_reason"]
    except requests.RequestException as e:
        print(f"stream interrupted after {sum(len(c) for c in chunks)} chars: {e}", file=sys.stderr)

    if finish != "stop":
        print(f"WARNING: the answer ended with finish_reason {finish!r} after "
              f"{sum(len(c) for c in chunks)} chars: 'length' means it reached max_tokens or the "
              f"server's context; None means the stream broke off.", file=sys.stderr)

    text = "".join(chunks)
    text = re.sub(r"<think>[\s\S]*?</think>", "", text).strip()
    return text or None


def parse_json_object(raw: str) -> dict | None:
    """The first JSON object in an answer. The model sometimes ends an otherwise
    complete one-object answer without its closing brace, so an answer that opens
    an object and never closes it is tried again with the brace added."""
    start = raw.find("{")
    if start < 0:
        return None
    end = raw.rfind("}")
    for text in ([raw[start:end + 1]] if end > start else []) + [raw[start:].rstrip() + "}"]:
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return None


def attempt_unescaped_quote_repair(line: str) -> dict | None:
    """Attempts to fix the specific, confirmed failure where a title's
    own literal double-quote character was copied into a JSON string
    without escaping it (e.g. a title itself formatted as `"Some
    Paper". I: Some Book`), which breaks the string boundary at that
    exact character and makes the rest of the line fail to parse even
    though the response was otherwise complete and correct.

    Strategy: walks the line character by character rebuilding a
    properly-escaped version, treating every double-quote as a literal
    character to escape UNLESS it is one of the small set of quote
    characters that legitimately delimit a JSON key or string boundary
    (immediately preceded by `{{`, `[`, `,`, `:`, or whitespace after
    those, or immediately followed by `:`, `,`, `}}`, `]`, or
    whitespace before those). This heuristic is not perfect and can
    misfire on unusual formatting, but the repaired result is always
    checked by confirming it actually parses as valid JSON before
    being trusted; if it still doesn't parse, this returns None and
    the caller's normal "line failed" handling applies, same as before
    this function existed. Confirmed on the real failing case that
    motivated this: successfully repairs it."""
    result_chars = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch != '"':
            result_chars.append(ch)
            i += 1
            continue

        prev_nonspace = None
        for j in range(len(result_chars) - 1, -1, -1):
            if not result_chars[j].isspace():
                prev_nonspace = result_chars[j]
                break
        next_nonspace = None
        for j in range(i + 1, n):
            if not line[j].isspace():
                next_nonspace = line[j]
                break

        is_boundary = (
            prev_nonspace in (None, "{", "[", ",", ":")
            or next_nonspace in (None, ":", ",", "}", "]")
        )
        if is_boundary:
            result_chars.append(ch)
        else:
            result_chars.append('\\"')
        i += 1

    candidate = "".join(result_chars)
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


def parse_batch_json(raw: str, expected_ids: set[str]) -> dict[str, dict] | None:
    """Parse newline-delimited JSON (JSONL): one complete, independent
    JSON object per line, each carrying its own community_id, groups,
    label, description, secondary_label, secondary_description, and
    unaccounted_titles.

    This replaced an earlier single-object format
    ({{cluster_id: {{...}}, ...}}) after five consecutive attempts at
    50 clusters in one call all failed the same way: Ollama's own
    server logs confirmed generation completed cleanly (200, no
    truncation flag) but the model had stopped partway through the
    single giant JSON object, leaving it syntactically invalid as a
    whole — so json.loads() on the complete response failed and EVERY
    cluster in the batch was lost, including ones the model had
    already finished writing correctly. JSONL fixes this structurally:
    each line is parsed independently, so a premature stop loses only
    the one incomplete line at the end, not every cluster that came
    before it in the same response.

    groups is the model's explicit sort of every title into thematic
    groups, done BEFORE writing label/description — this is the actual
    mechanism (not the after-the-fact unaccounted_titles check alone)
    meant to stop a high-citation-count title from dominating the
    label by default: the model has to decide which group is largest
    only after sorting everything, not build outward from whichever
    title it read first. secondary_label/secondary_description are
    optional per cluster — most clusters will have them empty.
    unaccounted_titles is a list (possibly empty) of titles that ended
    up alone in their own group — this makes "did the description
    cover every title" checkable programmatically (see main()'s
    coverage-warning output).

    Returns only entries that are well-formed and whose ID was
    actually asked for; logs any expected ID the model dropped or
    whose line failed to parse. Returns None only if literally zero
    lines parsed into a usable entry — any partial success returns
    whatever did parse, which is the whole point of the format change."""
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())

    result = {}
    n_lines_seen = 0
    n_lines_failed = 0
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        n_lines_seen += 1
        # A line may itself be truncated mid-object (the exact failure
        # this format is meant to make recoverable, not eliminate) —
        # skip just that one line, not the whole response. It may also
        # fail for a different, confirmed reason: a title containing
        # its own literal double-quote character (real case found:
        # `"Ett svenskt praktfynd..."`.) reproduced by the model
        # without escaping it, breaking the JSON string boundary
        # despite the response being otherwise complete and correct.
        # attempt_unescaped_quote_repair() targets that specific,
        # confirmed pattern before this line is given up on.
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            repaired = attempt_unescaped_quote_repair(line)
            if repaired is not None:
                entry = repaired
            else:
                n_lines_failed += 1
                continue
        if not isinstance(entry, dict):
            n_lines_failed += 1
            continue
        cid = entry.get("community_id")
        if cid is None:
            n_lines_failed += 1
            continue
        cid = str(cid)
        if cid not in expected_ids:
            continue
        if "label" not in entry or "description" not in entry:
            n_lines_failed += 1
            continue
        unaccounted = entry.get("unaccounted_titles")
        if not isinstance(unaccounted, list):
            unaccounted = []
        groups = entry.get("groups")
        if not isinstance(groups, list):
            groups = []
        result[cid] = {
            "label": entry["label"],
            "description": entry["description"],
            "secondary_label": entry.get("secondary_label") or "",
            "secondary_description": entry.get("secondary_description") or "",
            "unaccounted_titles": [str(t) for t in unaccounted],
            "groups": groups,
        }

    if n_lines_failed:
        print(f"{n_lines_failed} of {n_lines_seen} response line(s) failed to parse "
              f"(likely the response's final line, cut off mid-generation) — those "
              f"clusters are missing from this batch's result, everything else parsed "
              f"normally.", file=sys.stderr)

    if not result:
        return None

    missing = expected_ids - set(result.keys())
    if missing:
        print(f"response missing {len(missing)} expected cluster(s): {sorted(missing)}",
              file=sys.stderr)
    return result


def label_one_batch(
    cluster_ids: list[str], titles_by_cluster: dict[str, list[str]],
    base_url: str, model: str, temperature: float, timeout: int,
    num_ctx: int, num_predict: int, batch_label: str = "",
) -> dict[str, dict] | None:
    """Runs the LLM call and all per-cluster post-processing (sorting-gap
    check, secondary_label derivation by rank) for one batch of cluster
    IDs. Extracted from what was previously inline in main() so batching
    (see main()'s --batch-size) can call this once per sub-batch and
    merge results, instead of one call needing to hold every cluster's
    structure at once.

    Real motivation, not a hypothetical: five consecutive attempts at
    labeling 50 clusters in a single call all failed at nearly the same
    point (~18,000 output tokens, partway through the second cluster's
    entry) regardless of --num-predict, --num-ctx, or which machine ran
    it (confirmed on both a local M2 and a cluster GPU with 24GB
    dedicated VRAM). Checking the serving container's own logs directly
    confirmed generation completed cleanly and Ollama returned a normal
    200 response — the model itself decided its answer was finished at
    that point, producing malformed/incomplete JSON, not a resource
    limit being hit. This is a model-reliability-at-task-length problem,
    not a hardware problem, and no combination of the above flags fixed
    it. 25-cluster batches completed successfully and repeatedly
    throughout the same testing, which is why that's the default here.

    Returns None on total failure (call or parse failure) for this
    specific batch — the caller decides whether to abort the whole run
    or skip this batch and continue with the rest."""
    print(f"Labeling {len(cluster_ids)} cluster(s){batch_label} ({model}, "
          f"T={temperature})...", file=sys.stderr)

    clusters_block_parts = []
    for cid in cluster_ids:
        titles_block = "\n".join(f"  - {t}" for t in titles_by_cluster[cid])
        clusters_block_parts.append(f"### Cluster {cid}\n{titles_block}")
    clusters_block = "\n\n".join(clusters_block_parts)
    prompt = LABEL_PROMPT.format(n_clusters=len(cluster_ids), clusters_block=clusters_block, corpus=CORPUS, generic_labels=GENERIC_LABELS)

    raw = query_llm(base_url, model, prompt, temperature, timeout, num_ctx, num_predict)
    if raw is None:
        print(f"Call failed for batch{batch_label} — skipping.", file=sys.stderr)
        return None

    print(f"Raw response: {len(raw)} chars (~{len(raw) // 4} tokens) for "
          f"{len(cluster_ids)} cluster(s){batch_label}, "
          f"~{(len(raw) // 4) // max(len(cluster_ids), 1)} tokens/cluster.", file=sys.stderr)

    parsed = parse_batch_json(raw, expected_ids=set(cluster_ids))
    if parsed is None:
        print(f"Response was not valid JSON for batch{batch_label} — skipping. "
              f"Raw response follows:\n" + raw[:2000], file=sys.stderr)
        return None

    sorting_gaps = {}
    for cid in cluster_ids:
        if cid not in parsed:
            continue
        given_titles = set(titles_by_cluster[cid])
        grouped_titles = set()
        for group in parsed[cid]["groups"]:
            if isinstance(group, dict) and isinstance(group.get("titles"), list):
                grouped_titles.update(str(t) for t in group["titles"])
        missing_from_groups = given_titles - grouped_titles
        if missing_from_groups:
            sorting_gaps[cid] = missing_from_groups
            parsed[cid]["sorting_gap_titles"] = missing_from_groups

    secondary_group_sizes = {}
    for cid in cluster_ids:
        if cid not in parsed:
            continue
        entry = parsed[cid]
        groups = entry["groups"]
        sorted_groups = sorted(
            (g for g in groups if isinstance(g, dict)),
            key=lambda g: len(g.get("titles", [])),
            reverse=True,
        )
        original_unaccounted = set(entry["unaccounted_titles"])

        if len(sorted_groups) < 2:
            entry["secondary_label"] = ""
            entry["secondary_description"] = ""
            secondary_group_sizes[cid] = 0
            continue

        second = sorted_groups[1]
        second_titles = [str(t) for t in second.get("titles", [])]
        secondary_group_sizes[cid] = len(second_titles)

        if len(second_titles) >= 3:
            theme = str(second.get("theme", "")).strip()
            entry["secondary_label"] = theme
            entry["secondary_description"] = (
                f"A second group of {len(second_titles)} titles shares this theme."
            )
            entry["unaccounted_titles"] = [
                t for t in entry["unaccounted_titles"] if t not in second_titles
            ]
        else:
            entry["secondary_label"] = ""
            entry["secondary_description"] = ""
            merged = list(original_unaccounted) + [
                t for t in second_titles if t not in original_unaccounted
            ]
            entry["unaccounted_titles"] = merged

    for cid in parsed:
        parsed[cid]["secondary_group_size"] = secondary_group_sizes.get(cid, "")
        parsed[cid].setdefault("sorting_gap_titles", set())

    return parsed


def check_duplicate_labels(labels_by_cluster: dict[str, str]) -> dict[str, list[str]]:
    """Batching (see main()'s --batch-size) reintroduces a real risk
    the single-call design existed specifically to prevent: a batch has
    no visibility into any other batch's labels, so nothing stops two
    clusters in different batches from independently landing on the
    same or a near-identical label. This is a cheap, final, separate
    check across ALL batches' finished labels — not another LLM call
    (that would need a whole second pass and its own reliability
    testing this pipeline hasn't done); instead, a direct application
    of the existing check_agreement() word-overlap heuristic between
    every pair of labels. Same limits apply as documented there (false
    positives on real synonyms, no semantic understanding) — flags
    something worth a manual look, not a proven duplicate.

    Returns {label: [other cluster_ids with a flagged-similar label]}
    for every label involved in at least one flagged pair — empty dict
    if nothing was flagged."""
    flagged: dict[str, list[str]] = {}
    items = list(labels_by_cluster.items())
    for i in range(len(items)):
        cid_a, label_a = items[i]
        if not label_a:
            continue
        for j in range(i + 1, len(items)):
            cid_b, label_b = items[j]
            if not label_b:
                continue
            if check_agreement(label_a, label_b):
                flagged.setdefault(cid_a, []).append(cid_b)
                flagged.setdefault(cid_b, []).append(cid_a)
    return flagged


def check_agreement(label1: str, label2: str) -> bool:
    """Rough, embedding-free agreement check between two labels for the
    same cluster: lowercase, strip punctuation, split into words, drop
    short stopwords, and check whether the two label's word sets
    overlap by at least half of the smaller label's word count. This is
    a coarse heuristic, not a semantic comparison — "Viking Age
    Migration" and "Norse Population Movement" mean the same thing but
    share zero words and would be marked disagreeing. It will produce
    false disagreements on real synonyms and, in principle, could also
    produce false agreement on two labels that share surface words but
    differ in what they actually claim. Treat a flagged disagreement as
    "worth a look," not as proof the labels actually differ in meaning
    — and treat the absence of a flag as "the two labels share enough
    words to look similar," not as confirmation they're both correct.
    A proper fix would re-use the sentence-embedding model already in
    this pipeline (embed_titles.py) to compare labels by meaning rather
    than word overlap; not done here to avoid adding sentence-
    transformers as a dependency of label_clusters.py specifically,
    which currently only needs requests."""
    stopwords = {"the", "and", "of", "in", "a", "an", "to", "for", "on", "at", "from"}

    def words(label: str) -> set[str]:
        cleaned = re.sub(r"[^\w\s]", "", label.lower())
        return {w for w in cleaned.split() if w not in stopwords and len(w) > 2}

    w1, w2 = words(label1), words(label2)
    if not w1 or not w2:
        return w1 == w2
    overlap = len(w1 & w2)
    smaller = min(len(w1), len(w2))
    return overlap >= (smaller / 2)


def label_batch_with_retry(
    cluster_ids: list[str], titles_by_cluster: dict[str, list[str]],
    base_url: str, model: str, temperature: float, timeout: int,
    num_ctx: int, num_predict: int, batch_label: str,
) -> dict[str, dict] | None:
    """Runs one call for this batch (via label_one_batch). Since the
    response format is JSONL (see parse_batch_json), a single call can
    return a PARTIAL result — some clusters parsed successfully,
    others didn't (typically the last one or two, cut off mid-
    generation). Whatever succeeded is kept as-is.

    For clusters still missing after that one call, this does NOT
    retry the same-size batch again — retrying an unchanged request
    and hoping temperature-driven randomness produces a different
    outcome was tried and considered too weak a mechanism to justify
    keeping: it risks reproducing the exact same failure for no real
    reason to expect otherwise. Instead, missing clusters go straight
    to splitting the remaining set in half and calling this function
    again on each half (recursively, so a half that still fails splits
    again) — this is the part with real justification: if a batch is
    failing because of its own size/complexity, a genuinely smaller
    task is a different, easier request, not a repeat of the same one.
    A single cluster that still fails at that point is accepted as
    failed; the caller (main()) already handles partial failure by
    excluding only the specific clusters that never succeeded, not
    aborting the whole run.

    Returns the merged dict of every cluster that succeeded across
    this call and any splits, or None only if nothing in this batch
    (down to individual clusters) ever succeeded."""
    result = label_one_batch(
        cluster_ids, titles_by_cluster, base_url, model, temperature,
        timeout, num_ctx, num_predict, batch_label,
    )
    merged: dict[str, dict] = dict(result) if result else {}
    remaining = [cid for cid in cluster_ids if cid not in merged]

    if not remaining:
        return merged

    if len(remaining) == 1 and len(cluster_ids) > 1:
        # A single leftover cluster from a larger batch gets one request of
        # its own before it counts as failed.
        print(f"Cluster{batch_label} ({remaining[0]}) missing — trying it alone.", file=sys.stderr)
        alone = label_one_batch(
            remaining, titles_by_cluster, base_url, model, temperature,
            timeout, num_ctx, num_predict, f"{batch_label} [alone]",
        )
        if alone:
            merged.update(alone)
            return merged
    if len(remaining) <= 1:
        print(f"Cluster{batch_label} ({remaining[0]}) failed on its own request too — "
              f"giving up on it.", file=sys.stderr)
        return merged or None

    mid = len(remaining) // 2
    left, right = remaining[:mid], remaining[mid:]
    print(f"{len(remaining)} of {len(cluster_ids)} cluster(s) in batch{batch_label} missing "
          f"after one call — splitting into two smaller batches of {len(left)} and "
          f"{len(right)} and calling each separately, since a smaller batch is a genuinely "
          f"easier task, not a repeat of the same request.", file=sys.stderr)

    left_result = label_batch_with_retry(
        left, titles_by_cluster, base_url, model, temperature, timeout,
        num_ctx, num_predict, f"{batch_label} [split-left]",
    )
    right_result = label_batch_with_retry(
        right, titles_by_cluster, base_url, model, temperature, timeout,
        num_ctx, num_predict, f"{batch_label} [split-right]",
    )

    if left_result:

        merged.update(left_result)
    if right_result:
        merged.update(right_result)
    return merged or None


# ===================== duplicate-label check (from resolve_duplicate_labels.py) =====================

RESOLVE_PROMPT = """You are reviewing two cluster labels from a citation graph about {corpus}. Each cluster is a real, separate group of papers. A reader of the paper sees only the labels, not the titles. Judge whether the two labels, as written, let that reader tell the two clusters apart: does each label name something specific to its own cluster that the other label does not?

Label A: "{label_a}"
Cluster A titles:
{titles_a}

Label B: "{label_b}"
Cluster B titles:
{titles_b}

Answer with exactly one JSON object, one line, no other text:
{{"tell_apart": "yes" or "no", "reasoning": "one sentence on what each label names that the other does not, or why they do not"}}
"""


DIFFERENTIATE_PROMPT = """You are relabeling two clusters of academic paper titles from a citation graph about {corpus}. A reader cannot tell the two clusters apart from their current labels: {reasoning}

Cluster A, current label "{label_a}". Titles:
{titles_a}

Cluster B, current label "{label_b}". Titles:
{titles_b}

Write a new label and a one-sentence description for each cluster. Keep the main subject of each current label, as long as its titles support it, and add what sets that cluster apart from the other one, taken from its titles. The two new labels must differ from each other.

Answer with exactly one JSON object, one line, no other text:
{{"label_a": "...", "description_a": "one sentence", "label_b": "...", "description_b": "one sentence"}}
"""


def load_labels(path: Path) -> dict[str, dict]:
    with open(path, "r", encoding="utf-8", newline="") as f:
        return {row["community_id"]: row for row in csv.DictReader(f)}


def find_flagged_pairs(labels: dict[str, dict]) -> list[tuple[str, str]]:
    """Real, direct re-run of check_agreement() across every real pair
    of labeled clusters — O(n^2) over ~100 clusters is a few thousand
    cheap, local string comparisons, not a real cost, no need to cache
    or optimize this."""
    ids = sorted(labels.keys(), key=lambda x: int(x))
    pairs = []
    for i, id_a in enumerate(ids):
        for id_b in ids[i + 1:]:
            label_a = labels[id_a]["label"]
            label_b = labels[id_b]["label"]
            if check_agreement(label_a, label_b):
                pairs.append((id_a, id_b))
    return pairs


def differentiate_pair(
    id_a: str, id_b: str, labels: dict[str, dict], titles: dict[str, list[str]],
    reasoning: str, base_url: str, model: str, temperature: float, timeout: int,
    num_ctx: int, num_predict: int, n_titles: int | None = 10, seed: int | None = None,
) -> dict | None:
    """Real re-labeling, not a merge: the two clusters stay separate,
    real Girvan-Newman communities (that structural fact is not
    overridden by an LLM's judgment about title content), so both keep
    their own community_id and both get a fresh, explicitly
    differentiated label — the direct fix for *why* they collided
    (batching gave neither model call visibility into the other),
    not a workaround that hides the collision behind a shared label."""
    label_a = labels[id_a]["label"]
    label_b = labels[id_b]["label"]
    titles_a = "\n".join(f"- {t}" for t in titles.get(id_a, [])[:n_titles])
    titles_b = "\n".join(f"- {t}" for t in titles.get(id_b, [])[:n_titles])

    prompt = DIFFERENTIATE_PROMPT.format(corpus=CORPUS,
        reasoning=reasoning, titles_a=titles_a, titles_b=titles_b,
        label_a=label_a, label_b=label_b,
    )
    raw = query_llm(base_url, model, prompt, temperature, timeout, num_ctx, num_predict, seed)
    if raw is None:
        return None

    parsed = parse_json_object(raw)
    if parsed is None:
        print(f"  Could not parse differentiation response for {id_a}/{id_b}: {raw[:200]!r}", file=sys.stderr)
        return None

    required = {"label_a", "description_a", "label_b", "description_b"}
    if not required.issubset(parsed.keys()):
        print(f"  Differentiation response for {id_a}/{id_b} missing required keys: {parsed.keys()}", file=sys.stderr)
        return None

    return parsed


def resolve_pair(
    id_a: str, id_b: str, labels: dict[str, dict], titles: dict[str, list[str]],
    base_url: str, model: str, temperature: float, timeout: int,
    num_ctx: int, num_predict: int, n_titles: int | None = 10, seed: int | None = None,
) -> dict | None:
    label_a = labels[id_a]["label"]
    label_b = labels[id_b]["label"]
    titles_a = "\n".join(f"- {t}" for t in titles.get(id_a, [])[:n_titles])
    titles_b = "\n".join(f"- {t}" for t in titles.get(id_b, [])[:n_titles])

    prompt = RESOLVE_PROMPT.format(corpus=CORPUS,
        label_a=label_a, titles_a=titles_a, label_b=label_b, titles_b=titles_b,
    )
    raw = query_llm(base_url, model, prompt, temperature, timeout, num_ctx, num_predict, seed)
    if raw is None:
        return None

    parsed = parse_json_object(raw)
    if parsed is None:
        print(f"  Could not parse response for {id_a}/{id_b}: {raw[:200]!r}", file=sys.stderr)
        return None

    verdict = str(parsed.get("tell_apart", "")).strip().lower()
    if verdict not in ("yes", "no"):
        print(f"  Unexpected answer {verdict!r} for {id_a}/{id_b}", file=sys.stderr)
        return None

    return {
        "cluster_a": id_a, "label_a": label_a,
        "cluster_b": id_b, "label_b": label_b,
        "tell_apart": verdict,
        "reasoning": parsed.get("reasoning", ""),
    }


# ===================== servers =====================

class Servers:
    """The llama servers, shared by both graphs: one request at a time on
    each server, whichever graph it comes from."""
    def __init__(self, urls):
        self.urls = list(urls)
        self.free = queue.Queue()
        for u in self.urls:
            self.free.put(u)

    def call(self, fn, *args):
        url = self.free.get()
        try:
            return fn(url, *args)
        finally:
            self.free.put(url)

    def map(self, fn, items):
        """fn(url, item) for every item, spread over every server; results in item order."""
        who = getattr(_who, "graph", "")

        def one(item):
            _who.graph = who  # log lines from worker threads keep the graph name
            return self.call(fn, item)

        with ThreadPoolExecutor(max_workers=len(self.urls)) as pool:
            return list(pool.map(one, items))


# ===================== representatives step =====================

def representatives(cut_csv, out_csv, max_clusters=None):
    """select_representatives.py's main(): clusters of MIN_SIZE or more
    titled works, largest first, TOP_N works each by within-cluster degree,
    with the hub rule."""
    if TITLES_FORMAT == "csv":
        with open(TITLES, "r", encoding="utf-8", newline="") as f:
            titles = {r["id"]: r["title"].strip() for r in csv.DictReader(f) if (r.get("title") or "").strip()}
    else:
        titles = load_titles(TITLES)
    edges = load_edges(FULL_EDGELIST)
    with open(cut_csv, "r", encoding="utf-8", newline="") as f:
        membership = {r["node_id"]: r["community_id"] for r in csv.DictReader(f)}
    members_by_cluster = defaultdict(set)
    skipped_no_title = 0
    for node_id, cid in membership.items():
        if node_id not in titles:
            skipped_no_title += 1
            continue
        members_by_cluster[cid].add(node_id)
    qualifying = {c: m for c, m in members_by_cluster.items() if len(m) >= MIN_SIZE}
    order = sorted(qualifying, key=lambda c: len(qualifying[c]), reverse=True)
    if max_clusters is not None:
        order = order[:max_clusters]
    rows = []
    for cid in order:
        members = qualifying[cid]
        for rank, (node_id, deg) in enumerate(select_top_with_independence(members, edges, TOP_N, HUB_RATIO), start=1):
            rows.append({"community_id": cid, "name": node_id, "title": titles[node_id], "rank": rank,
                         "within_cluster_degree": deg, "cluster_size": len(members)})
    write_csv_atomic(out_csv, ["community_id", "name", "title", "rank", "within_cluster_degree", "cluster_size"], rows)
    say(f"representatives: {len(order)} clusters of {MIN_SIZE}+ titled works, {skipped_no_title} untitled works skipped")


# ===================== labels step =====================

LABEL_FIELDS = ["community_id", "label", "description", "secondary_label", "secondary_description",
                "unaccounted_titles", "groups_json", "titles_missing_from_groups", "secondary_group_size"]


def read_rows(path):
    if not Path(path).exists():
        return {}
    with open(path, "r", encoding="utf-8", newline="") as f:
        return {r["community_id"]: r for r in csv.DictReader(f)}


def labels(reps_csv, out_csv, servers):
    """label_clusters.py's main(): batches of BATCH_SIZE clusters, spread
    over every server; then up to LABEL_PASSES more passes for clusters
    still without a label (as the second pass on 6 Dec). Straight double
    quotes in titles become single quotes before the model sees them."""
    titles_by_cluster = defaultdict(list)
    with open(reps_csv, "r", encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            titles_by_cluster[r["community_id"]].append(r["title"].replace('"', "'"))
    all_ids = list(titles_by_cluster)
    rows = {}
    for attempt in range(1 + LABEL_PASSES):
        todo = [c for c in all_ids if c not in rows]
        if not todo:
            break
        say(f"labelling {len(todo)} cluster(s), pass {attempt + 1}")
        batches = [todo[i:i + BATCH_SIZE] for i in range(0, len(todo), BATCH_SIZE)]

        def run(url, numbered):
            n, ids = numbered
            label = f" (batch {n}/{len(batches)})" if len(batches) > 1 else ""
            return label_batch_with_retry(ids, titles_by_cluster, url, MODEL, TEMPERATURE,
                                          LABEL_TIMEOUT, LABEL_NUM_CTX, LABEL_NUM_PREDICT, label)

        for parsed in servers.map(run, list(enumerate(batches, start=1))):
            for cid, e in (parsed or {}).items():
                rows[cid] = {
                    "community_id": cid, "label": e["label"], "description": e["description"],
                    "secondary_label": e["secondary_label"], "secondary_description": e["secondary_description"],
                    "unaccounted_titles": " | ".join(e["unaccounted_titles"]),
                    "groups_json": json.dumps(e["groups"], ensure_ascii=False),
                    "titles_missing_from_groups": " | ".join(sorted(e.get("sorting_gap_titles", []))),
                    "secondary_group_size": e["secondary_group_size"],
                }
    missing = [c for c in all_ids if c not in rows]
    write_csv_atomic(out_csv, LABEL_FIELDS, [rows[c] for c in all_ids if c in rows])
    if missing:
        raise RuntimeError(f"clusters {missing} still have no label after {1 + LABEL_PASSES} passes")
    say(f"labels: all {len(all_ids)} clusters labelled")


# ===================== check step =====================

def check(unresolved_csv, reps_csv, out_dir, servers):
    """resolve_duplicate_labels.py's main(), in passes. Each pass takes the
    pairs check_agreement() flags over the current labels and has not yet
    judged with those labels, and resolves them in order; a pair whose labels
    a reader cannot tell apart gets two new labels, and later pairs see them. To use every GPU,
    every verdict of a pass is asked first in parallel; going through the
    pairs in order, a pair one of whose clusters an earlier pair renamed is
    judged again against the current labels, so every verdict sees exactly
    what it would one at a time. Renames can flag new pairs, so a pass
    follows while any flagged pair is unjudged, up to LABEL_PASSES passes
    after the first. Writes cluster_labels.csv, then
    duplicate_resolution.csv with the last verdict for each pair, and never
    changes its input."""
    all_rows = read_rows(unresolved_csv)
    labels_ = load_labels(unresolved_csv)
    titles = defaultdict(list)
    with open(reps_csv, "r", encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            titles[r["community_id"]].append(r["title"])
    pairs = find_flagged_pairs(labels_)
    say(f"check: {len(pairs)} pair(s) flagged across {len(labels_)} clusters")

    progress = {"done": 0, "total": 0}
    progress_lock = threading.Lock()

    def judge(url, pair):
        verdict = None
        for attempt in range(RENAME_TRIES):  # a failed request is asked again
            t, seed = try_temperature(attempt)
            verdict = resolve_pair(pair[0], pair[1], labels_, titles, url, MODEL, t,
                                   CHECK_TIMEOUT, CHECK_NUM_CTX, CHECK_NUM_PREDICT, seed=seed)
            if verdict is not None:
                break
        else:
            say(f"no verdict for {pair[0]}/{pair[1]} after {RENAME_TRIES} tries")
        with progress_lock:
            progress["done"] += 1
            if progress["done"] % 100 == 0 or progress["done"] == progress["total"]:
                say(f"check: {progress['done']} of {progress['total']} pairs judged")
        return verdict

    def rename(url, item):
        (a, b), verdict = item
        for attempt in range(RENAME_TRIES):
            t, seed = try_temperature(attempt)
            diff = differentiate_pair(a, b, labels_, titles, verdict["reasoning"], url, MODEL,
                                      t, CHECK_TIMEOUT, CHECK_NUM_CTX, CHECK_NUM_PREDICT, seed=seed)
            if diff is not None:
                return diff
        say(f"rename failed {RENAME_TRIES} times for {a}/{b}; their labels stay")
        return None

    results, judged, renamed_all, n_rejudged = {}, set(), set(), 0
    for attempt in range(1 + LABEL_PASSES):
        if attempt:
            pairs = [p for p in find_flagged_pairs(labels_)
                     if (p, labels_[p[0]]["label"], labels_[p[1]]["label"]) not in judged]
            if not pairs:
                break
            say(f"check: pass {attempt + 1}, {len(pairs)} flagged pair(s) not yet judged with their current labels")
        progress.update(done=0, total=len(pairs))
        first = servers.map(judge, pairs)
        renamed = set()
        # The pairs are settled in their flagged order: a pair sees the labels left by every
        # earlier pair that shares a cluster with it. Each round takes the pairs that share no
        # cluster with an earlier unsettled pair, so they run in parallel with the same result.
        pending = list(zip(pairs, first))
        while pending:
            blocked, batch, rest = set(), [], []
            for item in pending:
                (a, b), _ = item
                (rest if a in blocked or b in blocked else batch).append(item)
                blocked |= {a, b}
            again = [i for i, ((a, b), _) in enumerate(batch) if a in renamed or b in renamed]
            if again:
                progress.update(done=0, total=len(again))
                for i, v in zip(again, servers.map(judge, [batch[i][0] for i in again])):
                    batch[i] = (batch[i][0], v)
                n_rejudged += len(again)
            batch = [(p, v) for p, v in batch if v is not None]
            for (a, b), v in batch:
                judged.add(((a, b), labels_[a]["label"], labels_[b]["label"]))
                results[(a, b)] = v
            to_rename = [(p, v) for p, v in batch if v["tell_apart"] == "no"]
            for ((a, b), _), diff in zip(to_rename, servers.map(rename, to_rename)):
                if diff is None:
                    continue
                for cid, k in ((a, "a"), (b, "b")):
                    for target in (all_rows[cid], labels_[cid]):
                        target["label"], target["description"] = diff[f"label_{k}"], diff[f"description_{k}"]
                    renamed.add(cid)
            pending = rest
        renamed_all |= renamed
    left = [p for p in find_flagged_pairs(labels_) if (p, labels_[p[0]]["label"], labels_[p[1]]["label"]) not in judged]
    if left:
        say(f"check: {len(left)} flagged pair(s) still unjudged after {1 + LABEL_PASSES} passes")
    results = [results[p] for p in sorted(results, key=lambda p: (int(p[0]), int(p[1])))]
    out = Path(out_dir)
    write_csv_atomic(out / "cluster_labels.csv", LABEL_FIELDS, [all_rows[c] for c in sorted(all_rows, key=int)])
    write_csv_atomic(out / "duplicate_resolution.csv",
                     ["cluster_a", "label_a", "cluster_b", "label_b", "tell_apart", "reasoning"], results)
    n_no = sum(r["tell_apart"] == "no" for r in results)
    say(f"check: {len(results)} pairs judged, {n_no} with labels a reader cannot tell apart, {len(renamed_all)} clusters renamed, "
        f"{n_rejudged} pairs judged again after an earlier rename")


# ===================== groups step =====================

GROUP_PROMPT = """You are naming {n_groups} groups of clusters from a citation graph about {corpus}. Each cluster is a set of papers that cite each other, and each carries a label written from its papers' titles. Each group is a set of clusters whose papers cite each other more than their citations overall would predict. Under each group, its clusters are listed by their number of works, largest first, each with its citation links to other clusters in the same group.

{groups}

Write a name and a one-sentence description for each group, from its clusters' labels. The name is a phrase in title case, like the cluster labels. It says what most of the group's works are about, judged by the clusters' numbers of works; the links show which clusters hold the group together. When a second subject holds a large share of the group's works, the name joins both subjects. Each name must say what sets its group apart from the other groups.

Answer only with JSON, no other text:
{{"groups": [{{"group": "group number as given", "label": "...", "description": "one sentence"}}]}}"""

COVER_PROMPT = """A group of clusters from a citation graph about {corpus} has the name "{label}". Its clusters, each with its number of works:

{clusters}

Which of these clusters does the name cover, in that a reader of the name would expect the cluster's subject to be in the group? Answer only with JSON, no other text:
{{"covered": ["cluster number", ...]}}"""


WIDEN_PROMPT = """A group of clusters from a citation graph about {corpus} has the name "{label}". The clusters a reader would expect from that name hold {covered_pct} of the group's works. These clusters, holding {uncovered_pct} of the group's works, fall outside the name:

{uncovered}

The clusters the name covers:

{covered}

Write a new name and a one-sentence description for the group. The name is a phrase in title case, like the cluster labels, that says what most of the group's works are about, counting works across all its clusters, and joins two subjects when the clusters outside the current name hold a large share. These are the other groups' names, which the new name must stay distinct from: {others}.

Answer only with JSON, no other text:
{{"label": "...", "description": "one sentence"}}"""


def group_pair(a, b, labels_, titles, results, renamed, servers):
    """One flagged pair of group names: the verdict, and two new names when a reader cannot tell them apart."""
    verdict = None
    for attempt in range(RENAME_TRIES):
        t, seed = try_temperature(attempt)
        verdict = servers.call(lambda url: resolve_pair(a, b, labels_, titles, url, MODEL, t, CHECK_TIMEOUT,
                                                        CHECK_NUM_CTX, CHECK_NUM_PREDICT, n_titles=None, seed=seed))
        if verdict is not None:
            break
    if verdict is None:
        return
    results[(a, b)] = verdict
    if verdict["tell_apart"] != "no":
        return
    diff = None
    for attempt in range(RENAME_TRIES):
        t, seed = try_temperature(attempt)
        diff = servers.call(lambda url: differentiate_pair(a, b, labels_, titles, verdict["reasoning"], url, MODEL, t,
                                                           CHECK_TIMEOUT, CHECK_NUM_CTX, CHECK_NUM_PREDICT, n_titles=None, seed=seed))
        if diff is not None:
            break
    if diff is None:
        say(f"groups: rename failed {RENAME_TRIES} times for {a}/{b}; their names stay")
        return
    for g, k in ((a, "a"), (b, "b")):
        labels_[g]["label"], labels_[g]["description"] = diff[f"label_{k}"], diff[f"description_{k}"]
        renamed.add(g)


def group_labels(graph, lab, servers):
    """Names every group from the labels of all its clusters. 02 writes each
    cluster's group to cluster_groups.csv; the clusters of each group are
    listed by number of works, each with its citation links (in the graph's
    own edge list) to works in other clusters of the same group. All groups go
    in one request, so each name is written against the others, and the names
    then go through the cluster-label check, with every cluster label of the
    two groups in place of titles. Last, a separate request for each group
    asks which of its clusters the final name covers; the share of the group's
    works in those clusters is its coverage. Writes group_labels.csv
    (community_id, label, description, coverage, uncovered) and
    group_resolution.csv."""
    groups_csv = lab / "cluster_groups.csv"
    if not groups_csv.exists():
        say(f"groups: no {groups_csv.name} yet; render 02 to write it")
        return
    group_of = {r["community_id"]: r["group"] for r in csv.DictReader(open(groups_csv, encoding="utf-8", newline=""))}
    cluster = {r["node_id"]: r["community_id"] for r in csv.DictReader(open(cut_file(lab.parent), encoding="utf-8", newline=""))}
    cl_labels = load_labels(lab / "cluster_labels.csv")
    links, size = defaultdict(int), defaultdict(int)
    for c in cluster.values():
        size[c] += 1
    for src, tgt in load_edges(GRAPHS[graph]):
        a, b = cluster.get(src), cluster.get(tgt)
        if a and b and a != b and group_of.get(a) is not None and group_of.get(a) == group_of.get(b):
            links[a] += 1; links[b] += 1
    members = defaultdict(list)
    for c, g in group_of.items():
        if c in cl_labels:
            members[g].append(c)
    gids = sorted(members, key=int)
    listed = {g: sorted(members[g], key=lambda c: (-size[c], -links[c], int(c))) for g in gids}
    text = "\n\n".join(f"Group {g}:\n" + "\n".join(
        f"- {cl_labels[c]['label'].replace(chr(34), chr(39))} ({size[c]} works, {links[c]} links within the group)" for c in listed[g])
        for g in gids)
    prompt = GROUP_PROMPT.format(n_groups=len(gids), corpus=CORPUS, groups=text)
    rows = None
    for attempt in range(1 + LABEL_PASSES):
        t, seed = try_temperature(attempt)
        raw = servers.call(lambda url: query_llm(url, MODEL, prompt, t, LABEL_TIMEOUT, LABEL_NUM_CTX, LABEL_NUM_PREDICT, seed))
        obj = parse_json_object(raw or "")
        try:
            # the model may write the group as "3", 3 or "Group 3"; the number is what counts
            got = {re.sub(r"\D", "", str(e["group"])): e for e in obj["groups"]} if obj else {}
        except (KeyError, TypeError):
            got = {}
        if set(gids) <= set(got) and all(got[g].get("label") and got[g].get("description") for g in gids):
            rows = {g: {"community_id": g, "label": got[g]["label"], "description": got[g]["description"]} for g in gids}
            break
        missing = [g for g in gids if not (got.get(g) or {}).get("label")]
        say(f"groups: answer {attempt + 1} did not name every group (missing {', '.join(missing)}); "
            f"it began {(raw or '')[:300]!r}; asking again")
    if rows is None:
        raise RuntimeError(f"groups: no answer named every group after {1 + LABEL_PASSES} tries")
    labels_ = {g: dict(rows[g]) for g in gids}
    total = {g: sum(size[c] for c in listed[g]) for g in gids}

    # coverage: the share of each group's works in the clusters a reader would expect from its name
    def cover(url, g, attempt=0):
        t, seed = try_temperature(attempt)
        lines = "\n".join(f"- {c}: {cl_labels[c]['label'].replace(chr(34), chr(39))} ({size[c]} works)" for c in listed[g])
        raw = query_llm(url, MODEL, COVER_PROMPT.format(corpus=CORPUS, label=labels_[g]["label"], clusters=lines),
                        t, CHECK_TIMEOUT, CHECK_NUM_CTX, CHECK_NUM_PREDICT, seed)
        obj = parse_json_object(raw or "")
        try:
            got = {re.sub(r"\D", "", str(c)) for c in obj["covered"]} if obj else None
        except (KeyError, TypeError):
            got = None
        return None if got is None else got & set(listed[g])

    def cover_with_retry(url, g):
        for attempt in range(RENAME_TRIES):  # a failed request is asked again
            got = cover(url, g, attempt)
            if got is not None:
                return got
        return None

    def share(g, cov):
        return None if cov is None else sum(size[c] for c in cov) / total[g]

    def item(c):
        return f"- {cl_labels[c]['label'].replace(chr(34), chr(39))} ({size[c]} works)"

    # a name covering less than GROUP_MIN_COVERAGE of its group's works is rewritten from the
    # clusters it leaves out, and the new name is kept when it covers more
    def widen(url, g):
        best = cover_with_retry(url, g)
        for attempt in range(RENAME_TRIES):
            if best is None or share(g, best) >= GROUP_MIN_COVERAGE:
                break
            out = [c for c in listed[g] if c not in best]
            prompt = WIDEN_PROMPT.format(
                corpus=CORPUS, label=labels_[g]["label"], covered_pct=f"{share(g, best):.0%}",
                uncovered_pct=f"{1 - share(g, best):.0%}", uncovered="\n".join(item(c) for c in out),
                covered="\n".join(item(c) for c in listed[g] if c in best),
                others="; ".join(labels_[h]["label"] for h in gids if h != g))
            t, seed = try_temperature(attempt)
            new = parse_json_object(query_llm(url, MODEL, prompt, t, CHECK_TIMEOUT, CHECK_NUM_CTX, CHECK_NUM_PREDICT, seed) or "")
            try:
                new = new if new.get("label") and new.get("description") else None
            except (AttributeError, TypeError):
                new = None
            if new is None:
                continue
            old = dict(labels_[g])
            labels_[g].update(label=new["label"], description=new["description"])
            cov = cover_with_retry(url, g)
            if cov is not None and share(g, cov) > share(g, best):
                say(f"groups: group {g} renamed for coverage, {share(g, best):.2f} to {share(g, cov):.2f}: {new['label']!r}")
                best = cov
            else:
                labels_[g].update(label=old["label"], description=old["description"])
        return best

    covered = dict(zip(gids, servers.map(widen, gids)))
    # the cluster-label check, on the group names
    titles = {g: [cl_labels[c]["label"] for c in listed[g]] for g in gids}
    results, renamed, judged = {}, set(), set()
    for _pass in range(1 + LABEL_PASSES):
        todo = [p for p in find_flagged_pairs(labels_) if (p, labels_[p[0]]["label"], labels_[p[1]]["label"]) not in judged]
        if not todo:
            break
        for a, b in todo:
            if ((a, b), labels_[a]["label"], labels_[b]["label"]) in judged:
                continue  # an earlier rename in this pass already changed nothing for this pair
            judged.add(((a, b), labels_[a]["label"], labels_[b]["label"]))
            group_pair(a, b, labels_, titles, results, renamed, servers)
    # a group renamed by the check gets its coverage again
    again = [g for g in gids if g in renamed]
    covered.update(zip(again, servers.map(cover_with_retry, again)))
    for g in gids:
        labels_[g]["coverage"] = "" if covered[g] is None else f"{share(g, covered[g]):.2f}"
        labels_[g]["uncovered"] = "" if covered[g] is None else " | ".join(cl_labels[c]["label"] for c in listed[g] if c not in covered[g])
    write_csv_atomic(lab / "group_labels.csv", ["community_id", "label", "description", "coverage", "uncovered"], [labels_[g] for g in gids])
    write_csv_atomic(lab / "group_resolution.csv", ["cluster_a", "label_a", "cluster_b", "label_b", "tell_apart", "reasoning"],
                     [results[p] for p in sorted(results, key=lambda p: (int(p[0]), int(p[1])))])
    say(f"groups: {len(gids)} groups named, {len(results)} flagged pair(s) judged, "
        f"{sum(r['tell_apart'] == 'no' for r in results.values())} answered no, {len(renamed)} group(s) renamed; coverage "
        + ", ".join(f"{g}: {labels_[g]['coverage'] or 'n/a'}" for g in gids))


# ===================== layout step =====================

def layout(graph, d):
    """ForceAtlas2 (fa2_modified, Barnes-Hut, 1000 iterations by default) on
    the graph's own edge list. A citation between two works of the same
    cluster in cut.csv weighs LAYOUT_PULL, one between clusters weighs 1.
    Starting positions come from a fixed seed. Writes layout.csv: node_id, x, y."""
    import numpy as np
    import scipy.sparse as sp
    from fa2_modified import ForceAtlas2
    cluster = {r["node_id"]: r["community_id"] for r in csv.DictReader(open(cut_file(d), encoding="utf-8", newline=""))}
    edges = load_edges(GRAPHS[graph])
    names = list(dict.fromkeys([s for s, _ in edges] + [t for _, t in edges]))
    index = {n: i for i, n in enumerate(names)}
    a = np.array([index[s] for s, _ in edges]); b = np.array([index[t] for _, t in edges])
    w = np.array([LAYOUT_PULL if cluster.get(s) is not None and cluster.get(s) == cluster.get(t) else 1.0 for s, t in edges])
    n = len(names)
    m = sp.coo_matrix((np.r_[w, w], (np.r_[a, b], np.r_[b, a])), shape=(n, n)).tocsr()
    pos = np.random.default_rng(42).normal(size=(n, 2))
    fa2 = ForceAtlas2(outboundAttractionDistribution=False, edgeWeightInfluence=1.0, scalingRatio=2.0,
                      gravity=1.0, barnesHutOptimize=True, verbose=False)
    say(f"layout: ForceAtlas2 on {n} works, pull {LAYOUT_PULL:g}, {LAYOUT_ITERATIONS} iterations")
    xy = np.array(fa2.forceatlas2(m, pos=pos, iterations=LAYOUT_ITERATIONS))
    write_csv_atomic(d / "layout.csv", ["node_id", "x", "y"],
                     [{"node_id": names[i], "x": f"{xy[i, 0]:.4f}", "y": f"{xy[i, 1]:.4f}"} for i in range(n)])
    say(f"layout: wrote {d / 'layout.csv'}")


# ===================== llama servers =====================

def docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True).stdout.split()


def find_servers(n_max=None, wait_minutes=40):
    """The running containers that match llama_servers, by the host port each
    publishes. Waits for every server to report healthy, since a server that has
    just started takes a while to load its model, and reads the model's name."""
    global MODEL
    names = sorted(docker("ps", "--filter", f"name={LLAMA_SERVERS}", "--filter", "status=running", "--format", "{{.Names}}"))
    urls = []
    for name in names:
        out = subprocess.run(["docker", "port", name], capture_output=True, text=True).stdout
        port = re.search(r":(\d+)\s*$", out.strip().splitlines()[0]) if out.strip() else None
        if port:
            urls.append(f"http://localhost:{port.group(1)}")
    if n_max:
        urls = urls[:n_max]
    if not urls:
        raise RuntimeError(f"no running container matches {LLAMA_SERVERS!r}")
    say(f"waiting for {len(urls)} llama server(s) to report healthy")

    def healthy(url):
        for _ in range(wait_minutes * 6):
            try:
                if requests.get(f"{url}/health", timeout=5).status_code == 200:
                    return True
            except requests.RequestException:
                pass
            time.sleep(10)
        return False

    with ThreadPoolExecutor(max_workers=len(urls)) as pool:
        ok = list(pool.map(healthy, urls))
    if not all(ok):
        raise RuntimeError(f"not healthy after {wait_minutes} minutes: {[u for u, o in zip(urls, ok) if not o]}")
    models = {requests.get(f"{u}/v1/models", timeout=20).json()["data"][0]["id"] for u in urls}
    if len(models) != 1:
        raise RuntimeError(f"the llama servers serve different models: {sorted(models)}")
    MODEL = models.pop()
    say(f"{len(urls)} llama server(s) serving {MODEL}")
    return Servers(urls)


# ===================== running =====================

def plan(graph, out_root, forced):
    """For each step: (step, run?, reason). With a step named, the steps
    before it never run, and it and every step after it run. With none
    named, a step runs when an earlier step runs or when its output is
    missing or older than its inputs."""
    src, d = RESULTS / graph, out_root / graph
    edges, rlog = GRAPHS[graph], src / "removal_log.csv"
    lab = d / "labels"
    cutf = cut_file(d)
    done = (src / "run.log").exists() and "Done." in (src / "run.log").read_text(errors="ignore")
    checks = {
        "gn": (done and up_to_date([rlog], [edges]), "finished"),
        "cut": (cutf is not None and up_to_date([cutf], [edges, rlog]), "up to date"),
        "representatives": (cutf is not None and up_to_date([lab / "representatives.csv"], [cutf, TITLES, FULL_EDGELIST]), "up to date"),
        "labels": (up_to_date([lab / "cluster_labels_unresolved.csv"], [lab / "representatives.csv"])
                   and set(read_rows(lab / "representatives.csv")) <= set(read_rows(lab / "cluster_labels_unresolved.csv"))
                   if (lab / "representatives.csv").exists() else False, "every cluster labelled"),
        "check": (up_to_date([lab / "cluster_labels.csv", lab / "duplicate_resolution.csv"],
                             [lab / "cluster_labels_unresolved.csv", lab / "representatives.csv"]), "up to date"),
        "layout": (cutf is not None and up_to_date([d / "layout.csv"], [cutf, edges]), "up to date"),
        "groups": (up_to_date([lab / "group_labels.csv"], [lab / "cluster_groups.csv", lab / "cluster_labels.csv", edges])
                   if (lab / "cluster_groups.csv").exists() else True,
                   "up to date" if (lab / "cluster_groups.csv").exists() else "no cluster_groups.csv yet (02 writes it)"),
    }
    out, earlier = [], None
    for s in STEPS:
        fresh, why = checks[s]
        if forced is not None and STEPS.index(s) < STEPS.index(forced):
            out.append((s, False, f"before {forced}" + ("" if fresh else ", out of date")))
        elif forced is not None:
            out.append((s, True, "asked for" if s == forced else f"after {earlier}")); earlier = s
        elif earlier:
            out.append((s, True, f"after {earlier}")); earlier = s
        elif fresh:
            out.append((s, False, why))
        else:
            out.append((s, True, "missing or out of date")); earlier = s
    return out


def run_cpu(graph, out_root, steps, test):
    """gn, cut, representatives and layout for one graph, in its own process."""
    global _graph_default
    _graph_default = graph
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):  # the main process does the clean-up
        signal.signal(sig, signal.SIG_DFL)
    src, d = RESULTS / graph, out_root / graph
    if "gn" in steps:
        if test:
            say("no finished Girvan-Newman run; --test needs one"); return False
        if (src / "run.log").exists() and "Done." in (src / "run.log").read_text(errors="ignore"):
            # a finished run named on the command line starts over; the old folder is kept
            backup = src.with_name(f"{graph}_backup_{time.strftime('%Y%m%d_%H%M%S')}")
            src.rename(backup); say(f"previous run folder moved to {backup.name}")
        if not gn(graph, src, src):
            return False
    if "cut" in steps:
        d.mkdir(parents=True, exist_ok=True)
        cut(GRAPHS[graph], src / "removal_log.csv", d / "cut.csv")
    if "representatives" in steps:
        (d / "labels").mkdir(parents=True, exist_ok=True)
        representatives(cut_file(d), d / "labels" / "representatives.csv", max_clusters=3 if test else None)
    if "layout" in steps:
        layout(graph, d)
    return True


def run_gpu(graph, out_root, steps, servers):
    _who.graph = graph
    lab = out_root / graph / "labels"
    if "labels" in steps:
        labels(lab / "representatives.csv", lab / "cluster_labels_unresolved.csv", servers)
    if "check" in steps:
        check(lab / "cluster_labels_unresolved.csv", lab / "representatives.csv", lab, servers)
    if "groups" in steps:
        group_labels(graph, lab, servers)


def main():
    global _log_file
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("step", nargs="?", choices=STEPS, help="start at this step: skip the steps before it, and run it and every step after it")
    p.add_argument("--dry-run", action="store_true", help="list each step as run or skip; run nothing")
    p.add_argument("--test", action="store_true", help="cut to check on the 3 largest clusters, in results/test/, on 2 llama servers")
    a = p.parse_args()
    os.chdir(HERE)
    out_root = RESULTS / ("test" if a.test else "")
    forced = a.step or ("cut" if a.test else None)
    plans = {g: plan(g, out_root, forced) for g in GRAPHS}
    if a.test:
        plans = {g: [x for x in pl if x[0] not in ("gn", "layout")] for g, pl in plans.items()}
    if a.dry_run:
        for g, pl in plans.items():
            for s, run, why in pl:
                print(f"{g}: {s}: {'run' if run else 'skip'}, {why}")
        return
    lock = open(__file__)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("another copy of detect_and_label_clusters.py is running")
    out_root.mkdir(parents=True, exist_ok=True)
    _log_file = open(out_root / "detect_and_label_clusters.log", "a")
    sys.stdout, sys.stderr = Tee(sys.__stdout__), Tee(sys.__stderr__)
    stopping = threading.Event()

    def on_signal(signum, _frame):
        # Clean up straight away and exit, without waiting for requests or
        # model loads still in progress in other threads. SIGHUP comes when
        # the terminal or tmux window closes; a second signal during the
        # clean-up is ignored, so the clean-up always finishes.
        if stopping.is_set():
            return
        stopping.set()
        say(f"stopped by signal {signum}")
        os._exit(1)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, on_signal)
    say(f"started{' (test)' if a.test else ''}{' from ' + a.step if a.step else ''}")
    try:
        todo = {g: [s for s, run, _ in pl if run] for g, pl in plans.items()}
        for g, steps in todo.items():
            say(f"{g}: steps to run: {', '.join(steps) or 'none'}")
        cpu = {g: [s for s in st if s in ("gn", "cut", "representatives", "layout")] for g, st in todo.items()}
        ready, failed = [], []
        with ProcessPoolExecutor(max_workers=len(GRAPHS)) as pool:
            futures = {g: pool.submit(run_cpu, g, out_root, st, a.test) for g, st in cpu.items()}
            for g, f in futures.items():
                try:
                    (ready if f.result() else failed).append(g)
                except Exception as e:
                    say(f"{g}: failed: {e}"); failed.append(g)
        gpu = {g: [s for s in todo[g] if s in ("labels", "check", "groups")] for g in ready}
        gpu = {g: st for g, st in gpu.items() if st}
        if gpu:
            servers = find_servers(2 if a.test else None)
            with ThreadPoolExecutor(max_workers=len(gpu)) as pool:
                futures = {g: pool.submit(run_gpu, g, out_root, st, servers) for g, st in gpu.items()}
                for g, f in futures.items():
                    try:
                        f.result()
                        say(f"{g}: done")
                    except Exception as e:
                        say(f"{g}: failed: {e}"); failed.append(g)
        say(f"finished with failures: {', '.join(failed)}; see the lines above" if failed else "all steps finished")
    finally:
        pass


if __name__ == "__main__":
    main()
