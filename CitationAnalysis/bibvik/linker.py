"""
bibvik.linker — Link F1 PDFs to the seed paper's reference list by content.

Filenames are not evidence of what a PDF contains. Each PDF is linked to an
entry of the seed's reference list by what its first pages say:

  - doi:        the entry's DOI appears on pages 1-4
  - head:       the entry's title appears in the first 1500 characters of one
                of pages 1-4 (partial match on letters and digits only,
                spaces removed, so words run together by the PDF still match)
  - share:      share of the title's words of four letters or more found
                anywhere on pages 1-4
  - surname:    the first author's surname appears on pages 1-2
  - year:       the entry's year appears on pages 1-2
  - first_page: the entry's first page number appears in the head of page 1

A pair is eligible when doi, or head >= 0.9, or (share >= 0.6 and surname),
or (surname and year and first_page). Eligible pairs are scored and assigned
one to one with linear_sum_assignment, in two rounds: pairs with strong
evidence (doi or head >= 0.9) first, then the remaining PDFs and entries.

The result is written to output/pdf_links.csv with the evidence for every
link, and PDFs or entries left without a link are listed in the log.
"""

import csv
import logging
import re
import unicodedata
from pathlib import Path

logger = logging.getLogger(__name__)

_F = str.maketrans({"æ": "ae", "ø": "o", "å": "a", "ð": "d", "þ": "th", "ß": "ss", "ł": "l", "œ": "oe"})


def _fold(s: str) -> str:
    """Lower case, Nordic letters spelled out, accents removed, other scripts
    (Cyrillic) transliterated, so a title in references.csv matches the PDF."""
    from unidecode import unidecode
    s = "".join(c for c in unicodedata.normalize("NFKD", str(s or "").lower().translate(_F))
                if not unicodedata.combining(c))
    return unidecode(s).lower() if any(ord(c) > 0x24f for c in s) else s


def _sq(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _fold(s))


def load_seed_bibliography(path: str | Path) -> list[dict]:
    """
    Read the seed paper's reference list from a CSV file with the columns
    citekey, authors ("Family, Given; Family, Given"), year, title, venue,
    pages, doi and entry_type. Other columns are ignored.
    """
    rows = []
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            authors = []
            for a in (r.get("authors") or "").split(";"):
                a = a.strip()
                if not a:
                    continue
                fam, _, given = a.partition(",")
                authors.append({"family": fam.strip(), "given": given.strip()})
            rows.append({
                "citekey": r["citekey"].strip(),
                "author": authors,
                "year": (r.get("year") or "").strip()[:4],
                "date": (r.get("year") or "").strip(),
                "title": (r.get("title") or "").strip(),
                "venue": (r.get("venue") or "").strip(),
                "pages": (r.get("pages") or "").strip(),
                "doi": (r.get("doi") or "").strip().lower(),
                "entry_type": (r.get("entry_type") or "misc").strip(),
            })
    return rows


def _prepare(pages: list[str]) -> dict:
    """Folded and squashed forms of a PDF's first pages, computed once."""
    first4 = pages[:4]
    return {
        "heads": [_sq(p[:1500]) for p in first4],
        "text4": _sq(" ".join(first4)),
        "text2": _sq(" ".join(pages[:2])),
        "years2": " ".join(pages[:2]),
        "head1": (pages[0] if pages else "")[:1500],
    }


def _evidence(entry: dict, prep: dict) -> dict:
    from rapidfuzz import fuzz
    title = _sq(entry["title"])
    words = [w for w in re.findall(r"[a-z0-9]+", _fold(entry["title"])) if len(w) >= 4]
    share = sum(w in prep["text4"] for w in words) / len(words) if words else 0.0
    head = 0.0
    # the title cannot sit whole in a page head when under a third of its
    # words appear on the first pages at all, so the slower match is skipped
    if len(title) >= 8 and (share >= 0.34 or not words):
        for h in prep["heads"]:
            head = max(head, fuzz.partial_ratio(title, h) / 100)
    fam = _sq(entry["author"][0]["family"]) if entry["author"] else ""
    first_page = re.match(r"\s*(\d+)", entry.get("pages") or "")
    doi = _sq(entry.get("doi") or "")
    return {
        "doi": bool(doi) and doi in prep["text4"],
        "head": round(head, 3),
        "share": round(share, 3),
        "surname": bool(fam) and fam in prep["text2"],
        "year": bool(entry["year"]) and entry["year"] in prep["years2"],
        "first_page": bool(first_page) and re.search(rf"(?<!\d){first_page.group(1)}(?!\d)", prep["head1"]) is not None,
    }


def _eligible(e: dict) -> bool:
    return e["doi"] or e["head"] >= 0.9 or (e["share"] >= 0.6 and e["surname"]) or (e["surname"] and e["year"] and e["first_page"])


def _score(e: dict) -> float:
    return (3 * e["doi"] + 2 * e["head"] + e["share"] + 0.5 * e["surname"]
            + 0.3 * e["year"] + 0.3 * e["first_page"])


def link_pdfs(entries: list[dict], pdf_pages: dict[str, list[str]], out_csv: str | Path) -> dict[str, str]:
    """
    Link PDFs to entries. pdf_pages maps a PDF filename to its page texts.
    Returns {pdf filename: citekey} and writes out_csv.
    """
    import numpy as np
    from scipy.optimize import linear_sum_assignment

    pdfs = sorted(pdf_pages)
    ev = {}
    for p in pdfs:
        prep = _prepare(pdf_pages[p])
        for e in entries:
            x = _evidence(e, prep)
            if _eligible(x):
                ev[(p, e["citekey"])] = x

    links: dict[str, str] = {}
    for strong in (True, False):
        free_p = [p for p in pdfs if p not in links]
        taken = set(links.values())
        free_e = [e["citekey"] for e in entries if e["citekey"] not in taken]
        pairs = {k: v for k, v in ev.items() if k[0] in free_p and k[1] in free_e
                 and (not strong or v["doi"] or v["head"] >= 0.9)}
        if not pairs:
            continue
        rows = sorted({k[0] for k in pairs})
        cols = sorted({k[1] for k in pairs})
        cost = np.full((len(rows), len(cols)), 1e6)
        for (p, ck), v in pairs.items():
            cost[rows.index(p), cols.index(ck)] = -_score(v)
        ri, ci = linear_sum_assignment(cost)
        for i, j in zip(ri, ci):
            if cost[i, j] < 1e6:
                links[rows[i]] = cols[j]

    with open(out_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["citekey", "pdf", "score", "doi_on_page", "title_in_page_head", "title_words",
                    "surname_found", "year_found", "first_page_found"])
        for p, ck in sorted(links.items(), key=lambda x: x[1]):
            v = ev[(p, ck)]
            w.writerow([ck, p, round(_score(v), 3), v["doi"], v["head"], v["share"],
                        v["surname"], v["year"], v["first_page"]])

    unlinked_pdfs = [p for p in pdfs if p not in links]
    unlinked_entries = [e["citekey"] for e in entries if e["citekey"] not in set(links.values())]
    logger.info("Linked %d of %d PDFs to %d entries.", len(links), len(pdfs), len(entries))
    if unlinked_pdfs:
        logger.warning("PDFs with no link: %s", ", ".join(unlinked_pdfs))
    if unlinked_entries:
        logger.warning("Entries with no PDF: %s", ", ".join(unlinked_entries))
    return links


def read_links(path: str | Path) -> dict[str, str]:
    """Read output/pdf_links.csv into {pdf filename: citekey}."""
    with open(path, encoding="utf-8") as f:
        return {r["pdf"]: r["citekey"] for r in csv.DictReader(f)}
