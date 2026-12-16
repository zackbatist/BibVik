"""
Compare a run's citation graph with the October graph (data/bibliography.json):
edges in both, October edges missing from the run, edges the run has that
October lacks, and edges October removed by correction that are back.

Usage: python tools/compare_october.py OCTOBER_BIB RUN_GRAPH_STATE CORRECTIONS_ARCHIVE OUT_TXT
"""
import json, re, sys, yaml
from pathlib import Path
from collections import defaultdict, Counter
from rapidfuzz import fuzz
from bibvik.graph import _norm_author, _extract_year, _squash
OCT, NEW, CORR, OUT = map(Path, sys.argv[1:5])
old = json.loads(OCT.read_text())
nb = json.loads(NEW.read_text())
new = nb["bibliography"] if "bibliography" in nb else nb
def fy(e):
    au = (e.get("author") or [{}])[0]
    fam = _norm_author(au.get("family", "")) if isinstance(au, dict) else ""
    return fam, _extract_year(str(e.get("year") or e.get("date") or ""))
groups = defaultdict(list)
for k, e in new.items():
    groups[fy(e)].append(k)
def tscore(a, b):
    s, l = sorted((_squash(a), _squash(b)), key=len)
    if len(s) < 4: return 0
    if len(s) < 12: return 100 if s == l else 0
    n = min(len(s), 60); return fuzz.ratio(s[:n], l[:n])
# map each October work to a work of this run
omap, how = {}, Counter()
for k, e in old.items():
    if k in new and (new[k].get("generation") in ("P", "F1") or e.get("generation") in ("P", "F1")):
        omap[k] = k; how["same F1 key"] += 1; continue
    cands = [c for c in groups.get(fy(e), []) if new[c].get("generation") not in ("P", "F1") or c == k]
    oc = set(e.get("cited_by") or [])
    key = lambda c: (tscore(e.get("title", ""), new[c].get("title", "")) >= 90, len(oc & set(new[c].get("cited_by") or [])))
    best = max(cands, key=key, default=None)
    if best and key(best)[0]:
        omap[k] = best; how["title"] += 1; continue
    best = max(cands, key=lambda c: len(oc & set(new[c].get("cited_by") or [])), default=None)
    if best and oc & set(new[best].get("cited_by") or []):
        omap[k] = best; how["author, year and a shared citer"] += 1; continue
    how["no counterpart"] += 1
f1 = {k for k, e in new.items() if e.get("generation") in ("P", "F1")}
# October filed some citing papers under another work's key (Anchukaitis et
# al. 2017 as "harrison2016"). A citer whose key is an F1 key here stays as
# it is; any other is traced through the PDF its October entry was read
# from, as linked in this run's pdf_links.csv.
import csv
links = {}
lp = NEW.parent / "pdf_links.csv"
if lp.exists():
    with open(lp, newline="", encoding="utf-8") as fh:
        links = {r["pdf"]: r["citekey"] for r in csv.DictReader(fh)}
cmap, chow = {}, Counter()
for c in {c for e in old.values() for c in e.get("cited_by") or []}:
    pdf = (old.get(c) or {}).get("_source_pdf", "")
    if c in f1:
        cmap[c] = c; chow["same key"] += 1
    elif pdf in links:
        cmap[c] = links[pdf]; chow["other key, same PDF"] += 1
    else:
        cmap[c] = None; chow["not an F1 paper in this run"] += 1
renamed = {c: n for c, n in cmap.items() if n and n != c}
for o in old.values():
    if o.get("cited_by"):
        o["cited_by"] = [cmap.get(c) or f"[not F1] {c}" for c in o["cited_by"]]
back = defaultdict(set)
for o, n in omap.items():
    back[n].add(o)
def title(b, k): return (b.get(k, {}).get("title") or "")[:80]
def texts(c, n): return " || ".join((r.get("text") or "")[:120] for r in (new[n].get("_citations") or {}).get(c, []))[:250]
# October edges
both, lost_nowork, lost, notf1, seed_lost = 0, [], [], [], []
seed = next((k for k, e in new.items() if e.get("generation") == "P"), None)
for o, e in old.items():
    for c in e.get("cited_by") or []:
        n = omap.get(o)
        if c.startswith("[not F1]"): notf1.append((c, o))
        elif c == seed and (n is None or n not in f1) and c not in (new.get(n, {}).get("cited_by") or []): seed_lost.append((c, o))
        elif n is None: lost_nowork.append((c, o))
        elif c in (new[n].get("cited_by") or []): both += 1
        else: lost.append((c, o, n))
# this run's edges October lacks
added = []
for n, e in new.items():
    oc = set().union(*[set(old[o].get("cited_by") or []) for o in back.get(n, [])]) if back.get(n) else set()
    for c in e.get("cited_by") or []:
        if c not in oc: added.append((c, n, bool(back.get(n))))
# edges October removed by correction
removed = set()
for a in yaml.safe_load(CORR.read_text()) or []:
    if a.get("action") == "set" and a.get("field") == "cited_by":
        for c in re.findall(r"Removing (\S+) from cited_by", a.get("note") or ""):
            if cmap.get(c, c):
                removed.add((cmap.get(c, c), a.get("citekey")))
back_in = [(c, o, omap[o]) for c, o in removed if o in omap and c in (new[omap[o]].get("cited_by") or [])]
n_old = sum(len(e.get("cited_by") or []) for e in old.values())
n_new = sum(len(e.get("cited_by") or []) for e in new.values())
ff = lambda L, i, j: sum(1 for x in L if x[i] in f1 and x[j] in f1)
print(f"October: {len(old)} works, {n_old} edges | this run: {len(new)} works, {n_new} edges")
print("October works matched to this run:", dict(how))
print("October citing papers:", dict(chow))
print("   filed under another key in October:", ", ".join(f"{c} -> {n}" for c, n in sorted(renamed.items())))
print(f"October edges from citing papers that are not F1 papers here: {len(notf1)}",
      Counter(c for c, _ in notf1).most_common(10))
print(f"October edges from the seed paper to works that are not F1 papers: {len(seed_lost)}")
print(f"October edges also in this run: {both}")
print(f"other October edges missing here: {len(lost) + len(lost_nowork)} ({len(lost_nowork)} whose work has no counterpart; {ff(lost, 0, 2)} between two F1 papers)")
print(f"edges here that October lacks: {len(added)} ({sum(1 for x in added if not x[2])} to works October lacks; {ff(added, 0, 1)} between two F1 papers)")
print(f"edges October removed by correction: {len(removed)} | back in this run: {len(back_in)}")
print("missing here, by citing paper (top 10):", Counter(c for c, *_ in lost + lost_nowork).most_common(10))
print("added here, by citing paper (top 10):", Counter(c for c, *_ in added).most_common(10))
print("back in, by citing paper (top 10):", Counter(c for c, *_ in back_in).most_common(10))
with open(OUT, "w") as f:
    f.write("== October edges missing here (citer | October work | this run's work)\n")
    for c, o, n in sorted(lost): f.write(f"{c} | {o}: {title(old, o)} | {n}: {title(new, n)}\n")
    for c, o in sorted(lost_nowork): f.write(f"{c} | {o}: {title(old, o)} | no counterpart\n")
    f.write("\n== Edges here that October lacks (citer | work | text the citer printed)\n")
    for c, n, _ in sorted(added): f.write(f"{c} | {n}: {title(new, n)} | {texts(c, n)}\n")
    f.write("\n== Edges October removed that are back (citer | October work | this run's work | text)\n")
    for c, o, n in sorted(back_in): f.write(f"{c} | {o}: {title(old, o)} | {n} | {texts(c, n)}\n")
print("details:", OUT)
