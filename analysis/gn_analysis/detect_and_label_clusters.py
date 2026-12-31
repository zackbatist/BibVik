#!/usr/bin/env python3
"""detect_and_label_clusters.py — every step from the Girvan-Newman runs to
the final cluster labels, for the with-seed and the no-seed graph, in one
program:

    gn -> cut -> layout -> titles -> labels -> groups

  gn               Girvan-Newman, one edge per round, checkpointed after every
                   round, run until no edges are left (02 replays the removal
                   order past the cut for its subclusters).
  cut              The partition one round before the first removal that
                   leaves a work with no edges (the working partition).
  layout           ForceAtlas2 positions for every work, with citations inside a
                   cluster pulling layout_pull times harder than those between
                   clusters; 02 draws the cluster map from them.
  titles           Every titled work of each cluster of min_size or more titled
                   works, by within-cluster degree.
  labels           The model reads all the titles of a cluster and writes its
                   label and description, one request per cluster. A label whose
                   every word is also in another cluster's label is written again.
  groups           Once 02 has written each cluster's group to
                   labels/cluster_groups.csv, the model names every group from
                   the labels of all its clusters, listed by works, and each
                   name is rewritten from the clusters it leaves out while that
                   raises the share of the group's works it covers.

A step runs only when its output is missing or older than one of its inputs,
so the program can be run again at any time and picks up where it stopped.
Every output is written under a temporary name and renamed when complete.
labels and groups send their requests to the llama.cpp servers already
running, the containers that match llama_servers in the config; the program never stops
or starts them.

Run from analysis/gn_analysis, inside one tmux session (gn takes about 26 h):

    python detect_and_label_clusters.py            every step that is missing or out of date
    python detect_and_label_clusters.py labels     that step and every step after it, even if up to date
    python detect_and_label_clusters.py --dry-run  each step as run or skip, with the reason; runs nothing
    python detect_and_label_clusters.py --test     cut to labels on the 3 largest clusters, in results/test/, on 2 llama servers

Log: results/detect_and_label_clusters.log
Needs: igraph and requests (pip install igraph requests).

The Girvan-Newman and cut steps reproduce run_gn_analysis.R and
generate_multi_cut_communities.R exactly: the graph is built with R's vertex
order (every source, then every target, first appearance), collapsed to
undirected, and each round removes the first edge with the highest
betweenness.
"""

import argparse
import csv
import fcntl
import json
import math
import os
import queue
import re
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
MIN_SIZE = int(CFG["min_size"])
LABEL_PASSES = int(CFG["label_passes"])      # extra tries for a label or an answer, and extra rounds for repeated labels
RENAME_TRIES = int(CFG["rename_tries"])
LABEL_MAX_WORDS = 6
LAYOUT_PULL = float(CFG.get("layout_pull", 10))            # how much harder a citation inside a cluster pulls
LAYOUT_ITERATIONS = int(CFG.get("layout_iterations", 1000))
TEMPERATURE = float(CFG.get("temperature", 0))  # 0: the model always takes its most likely word, so a rerun gives the same answer
# A retry after a failed answer samples at this temperature with the try number as seed: at
# temperature 0 a retry would repeat the failed answer, and the fixed seed keeps reruns identical.
RETRY_TEMPERATURE = float(CFG.get("retry_temperature", 0.3))


def try_temperature(attempt):
    return (TEMPERATURE, None) if attempt == 0 else (RETRY_TEMPERATURE, attempt)
# The llama servers set their context size at launch, so NUM_CTX only documents what
# the requests need; a request longer than the servers' context fails and is asked again.
REQUEST_TIMEOUT, NUM_CTX, NUM_PREDICT = 300, 16384, 1000
GROUPS_NUM_PREDICT = 4000  # one answer names every group
STEPS = ["gn", "cut", "layout", "titles", "labels", "groups"]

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


# ===================== titles and links =====================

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
    (paper_id, degree) pairs sorted by degree descending, ties by id."""
    degree: dict[str, int] = defaultdict(int)
    for member in cluster_members:
        degree[member] = 0
    for src, tgt in edges:
        if src in cluster_members and tgt in cluster_members:
            degree[src] += 1
            degree[tgt] += 1
    return sorted(degree.items(), key=lambda kv: (-kv[1], kv[0]))


# ===================== requests to the model =====================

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
        "cache_prompt": False,  # a reused prompt cache can change the answer at temperature 0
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


def read_ids(path):
    with open(path, "r", encoding="utf-8", newline="") as f:
        return [r["community_id"] for r in csv.DictReader(f)]


def load_labels(path: Path) -> dict[str, dict]:
    with open(path, "r", encoding="utf-8", newline="") as f:
        return {row["community_id"]: row for row in csv.DictReader(f)}


SMALL_WORDS = {"the", "and", "of", "in", "a", "an", "to", "for", "on", "at", "from"}


def label_words(label):
    return set(re.findall(r"\w+", label.lower())) - SMALL_WORDS


def says_no_more(label, other):
    """True when every word of label, small words aside, is also in other."""
    return label_words(label) <= label_words(other)


def repeated_labels(labels_):
    """{id: ids whose labels say all that its label says}, for every such label. Takes {id: label}."""
    found = {}
    for c, label in labels_.items():
        others = [o for o, other in labels_.items() if o != c and says_no_more(label, other)]
        if others:
            found[c] = others
    return found


class Servers:
    """The llama servers, shared by every graph: one request at a time on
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


# ===================== titles step =====================

def titles_step(cut_csv, out_csv, max_clusters=None):
    """Every titled work of each cluster of MIN_SIZE or more titled works,
    largest cluster first, ranked by within-cluster degree in the full edge
    list, ties by id."""
    if TITLES_FORMAT == "csv":
        with open(TITLES, "r", encoding="utf-8", newline="") as f:
            titles = {r["id"]: r["title"].strip() for r in csv.DictReader(f) if (r.get("title") or "").strip()}
    else:
        titles = load_titles(TITLES)
    with open(cut_csv, "r", encoding="utf-8", newline="") as f:
        membership = {r["node_id"]: r["community_id"] for r in csv.DictReader(f)}
    members, inside, untitled = defaultdict(set), defaultdict(list), 0
    for node_id, cid in membership.items():
        if node_id in titles:
            members[cid].add(node_id)
        else:
            untitled += 1
    for src, tgt in load_edges(FULL_EDGELIST):
        if src in membership and membership[src] == membership.get(tgt):
            inside[membership[src]].append((src, tgt))
    order = sorted((c for c in members if len(members[c]) >= MIN_SIZE), key=lambda c: (-len(members[c]), int(c)))[:max_clusters]
    rows = [{"community_id": c, "name": n, "title": titles[n], "rank": rank, "within_cluster_degree": deg, "cluster_size": len(members[c])}
            for c in order for rank, (n, deg) in enumerate(rank_by_within_cluster_degree(members[c], inside[c]), start=1)]
    write_csv_atomic(out_csv, ["community_id", "name", "title", "rank", "within_cluster_degree", "cluster_size"], rows)
    say(f"titles: {len(rows)} titles in {len(order)} clusters of {MIN_SIZE}+ titled works, {untitled} untitled works skipped")


# ===================== labels step =====================

LABEL_PROMPT = """These are titles of works from one cluster of a citation graph about {corpus}.

{titles}
{apart}
Write a label that says what most of these works are about: a short phrase of 2 to {max_words} words in title case, specific enough to tell this cluster from others in the same graph. Labels like {generic} are too broad. Then write a one-sentence description of the cluster.

Answer with exactly one JSON object, no other text: {{"label": "...", "description": "..."}}"""

APART_PROMPT = """
Other clusters already have these labels, and the new label must say something that none of them says:
{others}
"""

LABEL_FIELDS = ["community_id", "label", "description", "first_label"]


def labels(titles_csv, out_csv, servers):
    """One request per cluster, with all its titles. A label over
    LABEL_MAX_WORDS, or one that says no more than a label it must differ
    from, is asked for again with the reason. Once every cluster has a label,
    each label that says no more than another cluster's is written again, from
    the same titles and the labels it repeats, until none is left or
    1 + LABEL_PASSES rounds are done. first_label keeps the label as first
    written."""
    titles = defaultdict(list)
    with open(titles_csv, "r", encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            titles[r["community_id"]].append(r["title"].replace('"', "'"))
    ids = sorted(titles, key=int)
    apart = defaultdict(set)  # the labels each cluster's label must differ from

    def fault(label, others):
        n = len(label.split())
        if n > LABEL_MAX_WORDS:
            return f'The label "{label}" has {n} words; the limit is {LABEL_MAX_WORDS}.'
        same = [o for o in others if says_no_more(label, o)]
        return f'The label "{label}" says nothing that "{same[0]}" does not say.' if same else None

    def write(url, c):
        others = sorted(apart[c])
        prompt = LABEL_PROMPT.format(
            corpus=CORPUS, titles="\n".join(f"- {t}" for t in titles[c]), generic=GENERIC_LABELS, max_words=LABEL_MAX_WORDS,
            apart=APART_PROMPT.format(others="\n".join(f"- {o}" for o in others)) if others else "")
        best, why = None, None
        for attempt in range(1 + LABEL_PASSES):
            t, seed = (TEMPERATURE, None) if why else try_temperature(attempt)  # the reason already makes it a new request
            obj = parse_json_object(query_llm(url, MODEL, prompt + (f"\n\n{why} Write another." if why else ""), t,
                                              REQUEST_TIMEOUT, NUM_CTX, NUM_PREDICT, seed) or "") or {}
            if not (isinstance(obj.get("label"), str) and obj["label"].strip() and isinstance(obj.get("description"), str)):
                continue
            best = {"label": obj["label"].strip(), "description": obj["description"].strip()}
            new = fault(best["label"], others)
            if new is None:
                return best
            if new == why:
                break  # the same answer again
            why = new
        if best:
            say(f"labels: cluster {c}: kept {best['label']!r}. {why}")
        return best

    say(f"labels: {len(ids)} clusters, {sum(len(v) for v in titles.values())} titles")
    got = dict(zip(ids, servers.map(write, ids)))
    missing = [c for c in ids if got[c] is None]
    if missing:
        raise RuntimeError(f"clusters {missing} have no label after {1 + LABEL_PASSES} tries")
    rows = {c: {"community_id": c, **got[c], "first_label": got[c]["label"]} for c in ids}
    for round_ in range(1 + LABEL_PASSES):
        found = repeated_labels({c: rows[c]["label"] for c in ids})
        if not found:
            break
        say(f"labels: round {round_ + 1}, {len(found)} label(s) say no more than another cluster's")
        todo = [c for c in ids if c in found]
        for c in todo:
            apart[c] |= {rows[o]["label"] for o in found[c]} | {rows[c]["label"]}
        for c, new in zip(todo, servers.map(write, todo)):
            if new:
                rows[c].update(new)
    left = repeated_labels({c: rows[c]["label"] for c in ids})
    write_csv_atomic(out_csv, LABEL_FIELDS, [rows[c] for c in ids])
    say(f"labels: all {len(ids)} clusters labelled, {sum(r['label'] != r['first_label'] for r in rows.values())} written again; "
        f"still repeating another: {', '.join(left) or 'none'}")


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


def group_labels(graph, lab, servers):
    """Names every group from the labels of all its clusters. 02 writes each
    cluster's group to cluster_groups.csv; the clusters of each group are
    listed by number of works, each with its citation links (in the graph's
    own edge list) to works in other clusters of the same group. All groups go
    in one request, so each name is written against the others; an answer in
    which one name says no more than another is asked for again. A separate
    request for each group then asks which of its clusters the name covers; the
    share of the group's works in those clusters is its coverage. Each name is
    rewritten from the clusters it leaves out, up to RENAME_TRIES times, and the
    new name is kept when it covers more. Writes group_labels.csv
    (community_id, label, description, coverage, uncovered)."""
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
        raw = servers.call(lambda url: query_llm(url, MODEL, prompt, t, REQUEST_TIMEOUT, NUM_CTX, GROUPS_NUM_PREDICT, seed))
        obj = parse_json_object(raw or "")
        try:
            # the model may write the group as "3", 3 or "Group 3"; the number is what counts
            got = {re.sub(r"\D", "", str(e["group"])): e for e in obj["groups"]} if obj else {}
        except (KeyError, TypeError):
            got = {}
        if set(gids) <= set(got) and all(got[g].get("label") and got[g].get("description") for g in gids):
            rows = {g: {"community_id": g, "label": got[g]["label"], "description": got[g]["description"]} for g in gids}
            if not repeated_labels({g: rows[g]["label"] for g in gids}):
                break
            say(f"groups: answer {attempt + 1} gives a name that says no more than another; asking again")
            continue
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
                        t, REQUEST_TIMEOUT, NUM_CTX, NUM_PREDICT, seed)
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

    first = {g: labels_[g]["label"] for g in gids}  # every rewrite sees the other groups' first names, whatever order they finish in

    # a name is rewritten from the clusters it leaves out, and the new name is kept when it covers more
    def widen(url, g):
        best = cover_with_retry(url, g)
        for attempt in range(RENAME_TRIES):
            if best is None or len(best) == len(listed[g]):
                break
            out = [c for c in listed[g] if c not in best]
            prompt = WIDEN_PROMPT.format(
                corpus=CORPUS, label=labels_[g]["label"], covered_pct=f"{share(g, best):.0%}",
                uncovered_pct=f"{1 - share(g, best):.0%}", uncovered="\n".join(item(c) for c in out),
                covered="\n".join(item(c) for c in listed[g] if c in best),
                others="; ".join(first[h] for h in gids if h != g))
            t, seed = try_temperature(attempt)
            new = parse_json_object(query_llm(url, MODEL, prompt, t, REQUEST_TIMEOUT, NUM_CTX, NUM_PREDICT, seed) or "")
            try:
                new = new if new.get("label") and new.get("description") else None
            except (AttributeError, TypeError):
                new = None
            if new is None or any(says_no_more(new["label"], first[h]) for h in gids if h != g):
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
    for g in gids:
        labels_[g]["coverage"] = "" if covered[g] is None else f"{share(g, covered[g]):.2f}"
        labels_[g]["uncovered"] = "" if covered[g] is None else " | ".join(cl_labels[c]["label"] for c in listed[g] if c not in covered[g])
    write_csv_atomic(lab / "group_labels.csv", ["community_id", "label", "description", "coverage", "uncovered"], [labels_[g] for g in gids])
    say(f"groups: {len(gids)} groups named; coverage " + ", ".join(f"{g}: {labels_[g]['coverage'] or 'n/a'}" for g in gids))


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
        "titles": (cutf is not None and up_to_date([lab / "cluster_titles.csv"], [cutf, TITLES, FULL_EDGELIST]), "up to date"),
        "labels": (up_to_date([lab / "cluster_labels.csv"], [lab / "cluster_titles.csv"])
                   and set(read_ids(lab / "cluster_titles.csv")) == set(read_ids(lab / "cluster_labels.csv"))
                   if (lab / "cluster_titles.csv").exists() else False, "every cluster labelled"),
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
    """gn, cut, titles and layout for one graph, in its own process."""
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
    if "titles" in steps:
        (d / "labels").mkdir(parents=True, exist_ok=True)
        titles_step(cut_file(d), d / "labels" / "cluster_titles.csv", max_clusters=3 if test else None)
    if "layout" in steps:
        layout(graph, d)
    return True


def run_gpu(graph, out_root, steps, servers):
    _who.graph = graph
    lab = out_root / graph / "labels"
    if "labels" in steps:
        labels(lab / "cluster_titles.csv", lab / "cluster_labels.csv", servers)
    if "groups" in steps:
        group_labels(graph, lab, servers)


def main():
    global _log_file
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("step", nargs="?", choices=STEPS, help="start at this step: skip the steps before it, and run it and every step after it")
    p.add_argument("--dry-run", action="store_true", help="list each step as run or skip; run nothing")
    p.add_argument("--test", action="store_true", help="cut to labels on the 3 largest clusters, in results/test/, on 2 llama servers")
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
        cpu = {g: [s for s in st if s in ("gn", "cut", "titles", "layout")] for g, st in todo.items()}
        ready, failed = [], []
        with ProcessPoolExecutor(max_workers=len(GRAPHS)) as pool:
            futures = {g: pool.submit(run_cpu, g, out_root, st, a.test) for g, st in cpu.items()}
            for g, f in futures.items():
                try:
                    (ready if f.result() else failed).append(g)
                except Exception as e:
                    say(f"{g}: failed: {e}"); failed.append(g)
        gpu = {g: [s for s in todo[g] if s in ("labels", "groups")] for g in ready}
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
