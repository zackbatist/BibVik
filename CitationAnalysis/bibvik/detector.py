"""
bibvik.detector — Unified multi-method citation detection.

For each paper, we throw every available method at the text and merge the
results. The goal is the most complete record of every work cited anywhere
in the document — bibliography section, body text, footnotes, or prose.

Detection methods (all applied to every paper):

    1. GROBID bibliography
       Structured entries from the PDF's reference list. GROBID uses ML
       models to parse these. Our TEI parser post-processes the output
       to split compound references (dash-abbreviated authors, merged
       entries). This is the richest source of metadata when it works,
       but fails on non-standard layouts, footnote-only papers, and
       humanities citation conventions.

    2. GROBID inline markers
       GROBID annotates <ref type="bibr"> elements in the body text,
       linking inline citations to bibliography entries. We extract
       (author, year) pairs from marker text independently of whether
       the bibliography entry was successfully parsed.

    3. Regex patterns
       Pattern matching for parenthetical and narrative citation forms
       in the raw body text, independent of GROBID. Catches standard
       author-year styles that GROBID missed. Handles non-English
       connectors (og, und, och, et). Cannot detect discursive or
       informal references.

    4. LLM body scan
       The local LLM reads each paragraph and identifies all referenced
       works, including discursive references ("as Smith argued in her
       2020 monograph"), organizational authors, and anything regex
       cannot capture. Slowest method but most flexible.

    5. LLM footnote extraction
       The local LLM reads each footnote and extracts full structured
       bibliographic metadata — not just (author, year) but title,
       journal, volume, pages, etc. Essential for papers that embed
       their bibliography in footnotes (e.g., Chicago footnote style).

    6. LLM bibliography re-parse from raw text
       GROBID writes a <div type="references"> in the TEI back section
       containing the original reference list as continuous raw text,
       including entries that span PDF page breaks. Page-break fragments
       cause GROBID's structured parser to produce garbage <biblStruct>
       entries (identifiable by forename-without-surname in the author
       field). We send the full raw text to the LLM in one call and get
       back structured references. For entries GROBID parsed correctly,
       deduplication catches them; for page-break fragments and other
       parsing failures, the LLM version fills the gap. Only applied when
       an LLM config is available and the references div is non-empty.
       The list is sent in pieces cut between entries, so long lists do
       not run past the answer's token limit.

    7. LLM page scan
       The local LLM reads every page of the PDF's own text layer and lists
       every work the page cites, full or short, wherever it appears:
       reference list, footnotes, endnotes, body text or captions. It does
       not depend on GROBID finding a reference section or footnotes, so
       it covers every layout and citation style the same way. Short
       references are matched to full ones; those with no full match keep
       their author and year, which go through the same path as in-text
       citations. Applied when page texts and an LLM config are
       available.

After detection, results from all methods are merged and deduplicated
into a unified set of citations. Each citation is tagged with which
methods found it (provenance tracking). Completeness is measured per paper
as the share of in-text citations (Methods 2-4) that match an extracted
entry (Methods 1, 5, 6, 7).

Every LLM call runs with reasoning switched off in the request, at
temperature 0 with a fixed seed (configurable), and reads the answer's
JSON leniently enough that control characters copied from the PDF text do
not invalidate it. A piece of text whose answer cannot be read is split
and retried.

The output is a list of CitationRecord dicts, each representing one
unique cited work with all available metadata and provenance.
"""

import json
import logging
import re
from typing import Any

from unidecode import unidecode

from .utils import extract_year, norm_author, llm_request, parse_llm_json, llm_settings
from .tei_parser import (
    parse_tei_references,
    parse_tei_body,
    parse_tei_header,
    parse_tei_footnotes,
    get_body_text,
    get_raw_references_text,
    parse_tei_xml,
    TEI_NAMESPACE,
)

logger = logging.getLogger(__name__)


# =============================================================================
# Regex patterns (Method 3)
# =============================================================================

_NAME = r"[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ]+(?:[-'][A-ZÀ-ÖØ-Þa-zà-öø-ÿ]+)*"
_PARTICLE = r"(?:(?:de|van|von|di|el|al-|La|Le|Mc|Mac|O')\s+)?"
_FULL_NAME = _PARTICLE + _NAME
_AND = r"(?:and|&|og|und|och|et|ja)"
_YEAR = r"(?:19|20)\d{2}[a-c]?"

_SINGLE_CITE = (
    r"(?:" + _FULL_NAME + r")"
    r"(?:\s+" + _AND + r"\s+" + _FULL_NAME + r")?"
    r"(?:\s+et\s+al\.?)?"
    r"\s+"
    r"(?:" + _YEAR + r")"
    r"(?:\s*[,:]\s*(?:(?:pp?\.\s*)?\d+(?:\s*[-\u2013\u2014]\s*\d+)?|fig\.\s*\d+|table\s*\d+))?"
)

_PAREN_PATTERN = r"\(" + _SINGLE_CITE + r"(?:\s*;\s*" + _SINGLE_CITE + r")*" + r"\)"
_NARRATIVE_PATTERN = (
    r"(?:" + _FULL_NAME + r")"
    r"(?:\s+" + _AND + r"\s+" + _FULL_NAME + r")?"
    r"(?:\s+et\s+al\.?)?"
    r"\s*\(\s*" + _YEAR
    + r"(?:\s*[,:]\s*(?:(?:pp?\.\s*)?\d+(?:\s*[-\u2013\u2014]\s*\d+)?))?"
    + r"\s*\)"
)
_AY_PATTERN = (
    r"(" + _FULL_NAME + r")"
    r"(?:\s+" + _AND + r"\s+" + _FULL_NAME + r")?"
    r"(?:\s+et\s+al\.?)?"
    r"\s+(" + _YEAR + r")"
)
_NAY_PATTERN = (
    r"(" + _FULL_NAME + r")"
    r"(?:\s+" + _AND + r"\s+" + _FULL_NAME + r")?"
    r"(?:\s+et\s+al\.?)?"
    r"\s*\(\s*(" + _YEAR + r")"
)

try:
    _PAREN_RE = re.compile(_PAREN_PATTERN, re.UNICODE)
    _NARRATIVE_RE = re.compile(_NARRATIVE_PATTERN, re.UNICODE)
    _AY_RE = re.compile(_AY_PATTERN, re.UNICODE)
    _NAY_RE = re.compile(_NAY_PATTERN, re.UNICODE)
except re.error:
    # Simplified fallbacks for strict regex engines (Python 3.14+)
    _PAREN_RE = re.compile(
        r'\([A-Z\u00C0-\u00D6][a-z\u00E0-\u00F6]+(?:\s+(?:and|&|og|und|och|et)\s+'
        r'[A-Z\u00C0-\u00D6][a-z\u00E0-\u00F6]+)?(?:\s+et\s+al\.?)?\s+'
        r'(?:19|20)\d{2}[a-c]?[^)]*\)', re.UNICODE)
    _NARRATIVE_RE = re.compile(
        r'[A-Z\u00C0-\u00D6][a-z\u00E0-\u00F6]+(?:\s+(?:and|&|og|und|och|et)\s+'
        r'[A-Z\u00C0-\u00D6][a-z\u00E0-\u00F6]+)?(?:\s+et\s+al\.?)?\s*\(\s*'
        r'(?:19|20)\d{2}[a-c]?[^)]*\)', re.UNICODE)
    _AY_RE = re.compile(
        r'([A-Z\u00C0-\u00D6][a-z\u00E0-\u00F6]+)\s+(?:(?:and|&|og|und|och|et)\s+'
        r'[A-Z\u00C0-\u00D6][a-z\u00E0-\u00F6]+\s+)?(?:et\s+al\.?\s+)?'
        r'((?:19|20)\d{2}[a-c]?)', re.UNICODE)
    _NAY_RE = re.compile(
        r'([A-Z\u00C0-\u00D6][a-z\u00E0-\u00F6]+)\s*(?:(?:and|&|og|und|och|et)\s+'
        r'[A-Z\u00C0-\u00D6][a-z\u00E0-\u00F6]+\s*)?(?:et\s+al\.?\s*)?\(\s*'
        r'((?:19|20)\d{2}[a-c]?)', re.UNICODE)


# =============================================================================
# LLM prompts (Methods 4 and 5)
# =============================================================================

_LLM_BODY_DETECT = """You are an expert at identifying bibliographic references in academic text. Find ALL works cited or referenced in this passage.

## Passage
---
{text}
---

Include: formal citations (Smith 2020), narrative (Smith (2020) argued...), discursive ("as Smith argued in her 2020 monograph"), organizational authors (UNESCO 2019), non-English styles.

For each work: {{"first_author": "<family name>", "year": "<4 digits>"}}
Respond ONLY with a JSON array. If none: []
/no_think"""




_LLM_BODY_DETECT_BATCH = """You are an expert at identifying bibliographic references in academic text. Find ALL works cited or referenced in each passage below.

{passages}

For each work found across ALL passages: {{"first_author": "<family name>", "year": "<4 digits>"}}
Respond ONLY with a single flat JSON array containing all citations found. If none: []
/no_think"""


_LLM_FOOTNOTE_EXTRACT = """You are an expert at extracting bibliographic references from academic footnotes. This footnote may contain one or more references to published works embedded in prose.

## Footnote text
---
{text}
---

For EACH distinct published work referenced, extract as much metadata as you can:
- first_author_family: family/surname of the first author
- first_author_given: given name(s) or initials of the first author
- additional_authors: list of {{"family": "...", "given": "..."}} for co-authors (empty list if sole author)
- year: publication year (4 digits)
- title: title of the article, chapter, or book
- container_title: journal name, book title (for chapters), or series name (empty string if standalone book)
- volume: volume number (empty string if n/a)
- pages: page range (empty string if n/a)
- doi: DOI if mentioned (empty string if not)
- entry_type: one of "article", "book", "incollection", "inproceedings", "thesis", "misc"

Respond ONLY with a JSON array. If no references: []
Example: [{{"first_author_family": "Sindbæk", "first_author_given": "Søren M.", "additional_authors": [], "year": "2007", "title": "The Small World of the Vikings", "container_title": "Norwegian Archaeological Review", "volume": "40", "pages": "59-74", "doi": "", "entry_type": "article"}}]
/no_think"""


_LLM_BIB_REPARSE = """You are an expert at parsing academic bibliography sections. The text below is a raw reference list extracted from a PDF. Some entries may span original page breaks and appear garbled or truncated — do your best to recover them.

## Reference list text
---
{text}
---

IMPORTANT — compound citations: this text often contains SEVERAL distinct
works packed into one dense run, separated by semicolons, with the years
sometimes listed together before the author list. Split every such run into
one entry PER work. Do not create a single entry that covers multiple works,
and do not leave any named work out.

Example of a compound run and its correct split:

Input text: "Riddersporre, 1988; Riddersporre, Reisnert, and Skansjö, 1989;
Tesch, 1992; Anglert, 1995."

Correct output — FOUR separate entries, not one:
[
  {{"first_author_family": "Riddersporre", "first_author_given": "", "additional_authors": [], "year": "1988", "title": "", "container_title": "", "volume": "", "pages": "", "doi": "", "entry_type": "misc"}},
  {{"first_author_family": "Riddersporre", "first_author_given": "", "additional_authors": [{{"family": "Reisnert", "given": ""}}, {{"family": "Skansjö", "given": ""}}], "year": "1989", "title": "", "container_title": "", "volume": "", "pages": "", "doi": "", "entry_type": "misc"}},
  {{"first_author_family": "Tesch", "first_author_given": "", "additional_authors": [], "year": "1992", "title": "", "container_title": "", "volume": "", "pages": "", "doi": "", "entry_type": "misc"}},
  {{"first_author_family": "Anglert", "first_author_given": "", "additional_authors": [], "year": "1995", "title": "", "container_title": "", "volume": "", "pages": "", "doi": "", "entry_type": "misc"}}
]

Note that in this example none of the four works have a recoverable title —
that is normal and expected for a bare in-text list like this. Leave title
as an empty string rather than guessing or copying another entry's title
into it. It is far better to return four correctly-separated entries with
no title than one entry that merges several different works together.

For EACH distinct published work in the list, extract:
- first_author_family: family/surname of the first author
- first_author_given: given name(s) or initials of the first author
- additional_authors: list of {{"family": "...", "given": "..."}} for co-authors (empty list if sole author)
- year: publication year (4 digits)
- title: title of the article, chapter, or book (empty string if not present in the text — never invent or copy one from a different entry)
- container_title: journal name, book title (for chapters), or series name (empty string if standalone book)
- volume: volume number (empty string if n/a)
- pages: page range (empty string if n/a)
- doi: DOI if present (empty string if not)
- entry_type: one of "article", "book", "incollection", "inproceedings", "thesis", "misc"

Respond ONLY with a JSON array. If no references: []
/no_think"""


# =============================================================================
# Main detection function
# =============================================================================

def detect_all_citations(
    tei_xml: str,
    source_pdf: str = "",
    llm_config: dict | None = None,
    grobid_refs: list[dict] | None = None,
    paragraphs: list[dict] | None = None,
    page_texts: list[str] | None = None,
) -> dict:
    """
    Apply all detection methods to one paper and return merged results.

    method_counts["llm_failed_requests"] counts the LLM requests for this
    paper that got no usable answer (a timeout, an error). Failed answers are
    not cached, so a rerun sends only those requests again.

    Args:
        tei_xml:      Raw TEI-XML string from GROBID.
        source_pdf:   PDF filename (for logging and provenance).
        llm_config:   LLM config dict. If None, methods 4+5 are skipped.
        grobid_refs:  Pre-parsed GROBID bibliography entries (optional).
        paragraphs:   Pre-parsed body paragraphs (optional).
        page_texts:   Text of each PDF page (optional). Method 7 runs only
                      when these are given and an LLM config is available.

    Returns:
        Dict with:
        - citations: dict mapping (author, year) → CitationRecord
        - rich_entries: list of dicts with full metadata (from GROBID bib
          and LLM footnote extraction) — these have more than just author+year
        - method_counts: dict mapping method name → number of unique citations
        - completeness: share of in-text citations (Methods 2-4) matched by an
          extracted entry (Methods 1, 5, 6, 7), the citations not matched, and
          Method 7's page statistics
        - source_pdf: the PDF filename
    """
    from .utils import llm_failures
    llm_failures(reset=True)
    stem = source_pdf.replace(".pdf", "")[:50]

    # Parse TEI if we haven't already
    if grobid_refs is None:
        grobid_refs = parse_tei_references(tei_xml)
    if paragraphs is None:
        paragraphs = parse_tei_body(tei_xml)

    root = parse_tei_xml(tei_xml)
    raw_text = get_body_text(tei_xml)

    # ── Method 1: GROBID bibliography ──
    m1_citations, m1_rich = _method_grobid_bibliography(grobid_refs)
    logger.debug("%s: reference list extraction: %d entries", stem, len(m1_citations))

    # ── Method 2: GROBID inline markers ──
    m2_citations = _method_grobid_inline(root) if root is not None else {}
    logger.debug("%s: inline citation markers: %d citations", stem, len(m2_citations))

    # ── Method 3: Regex ──
    m3_citations = _method_regex(raw_text) if raw_text else {}
    logger.debug("%s: text pattern matching: %d citations", stem, len(m3_citations))

    # ── Method 4: LLM body scan ──
    m4_citations = {}
    if llm_config and paragraphs:
        m4_citations = _method_llm_body(paragraphs, llm_config)
        logger.debug("%s: LLM body scan: %d citations", stem, len(m4_citations))

    # ── Method 5: LLM footnote extraction ──
    m5_citations = {}
    m5_rich = []
    footnotes = parse_tei_footnotes(tei_xml) if tei_xml else []
    if llm_config and footnotes:
        m5_citations, m5_rich = _method_llm_footnotes(footnotes, llm_config)
        logger.debug("%s: LLM footnote extraction: %d citations, %d rich entries",
                     stem, len(m5_citations), len(m5_rich))

    # ── Method 6: LLM bibliography re-parse from raw text ──
    m6_citations = {}
    m6_rich = []
    if llm_config and tei_xml:
        raw_refs_text = get_raw_references_text(tei_xml)
        if raw_refs_text:
            m6_citations, m6_rich = _method_llm_bib_reparse(
                raw_refs_text, llm_config, raw_refs_units=_raw_reference_units(tei_xml))
            logger.debug("%s: LLM bibliography re-parse: %d citations, %d rich entries",
                         stem, len(m6_citations), len(m6_rich))

    # ── Method 7: LLM page scan ──
    m7_citations, m7_rich, m7_stats = {}, [], {}
    if llm_config and page_texts:
        m7_citations, m7_rich, m7_stats = _method_llm_page_scan(page_texts, llm_config)
        logger.debug("%s: LLM page scan: %d citations, %d rich entries",
                     stem, len(m7_citations), len(m7_rich))

    # ── Merge ──
    merged = _merge_all(
        ("grobid_bib", m1_citations),
        ("grobid_inline", m2_citations),
        ("regex", m3_citations),
        ("llm_body", m4_citations),
        ("llm_footnote", m5_citations),
        ("llm_bib_reparse", m6_citations),
        ("llm_page_scan", m7_citations),
    )

    rich_entries = m1_rich + m5_rich + m6_rich + m7_rich

    # ── Completeness ──
    intext = _merge_all(
        ("grobid_inline", m2_citations),
        ("regex", m3_citations),
        ("llm_body", m4_citations),
    )
    coverage, not_found = _intext_coverage(intext, rich_entries)
    completeness = {
        "intext_citations": len(intext),
        "intext_coverage": coverage,
        "intext_not_found": not_found,
        "page_scan": m7_stats,
    }

    method_counts = {
        "reference_list": len(m1_citations),
        "inline_markers": len(m2_citations),
        "text_patterns": len(m3_citations),
        "llm_body_scan": len(m4_citations),
        "llm_footnotes": len(m5_citations),
        "llm_bib_reparse": len(m6_citations),
        "llm_page_scan": len(m7_citations),
        "merged_total": len(merged),
        "intext_coverage": coverage,
        "llm_failed_requests": llm_failures(),
    }

    logger.info(
        "%s: %d unique citations  "
        "(reference list: %d, inline markers: %d, text patterns: %d, "
        "LLM body: %d, LLM footnotes: %d, LLM bib re-parse: %d, LLM page scan: %d)  "
        "in-text coverage: %s",
        stem, len(merged),
        len(m1_citations), len(m2_citations), len(m3_citations),
        len(m4_citations), len(m5_citations), len(m6_citations), len(m7_citations),
        coverage,
    )

    return {
        "citations": merged,
        "rich_entries": rich_entries,
        "method_counts": method_counts,
        "completeness": completeness,
        "source_pdf": source_pdf,
    }


# =============================================================================
# Method 1: GROBID bibliography
# =============================================================================

def _method_grobid_bibliography(refs: list[dict]) -> tuple[dict, list[dict]]:
    """Extract (author, year) pairs and rich metadata from GROBID bib entries."""
    citations = {}
    rich = []

    for ref in refs:
        authors = ref.get("author", [])
        family = authors[0].get("family", "") if authors else ""
        year = _extract_year(ref.get("date", ""))

        if family and year:
            key = (_norm(family), year)
            if key not in citations:
                citations[key] = {
                    "author": family,
                    "year": year,
                    "methods": ["grobid_bib"],
                    "occurrences": 1,
                    "contexts": [],
                }

        # Rich entry: full metadata for graph building
        if ref.get("title") or ref.get("_raw_citation"):
            rich.append(ref)

    return citations, rich


# =============================================================================
# Method 2: GROBID inline markers
# =============================================================================

def _method_grobid_inline(root) -> dict:
    """Extract (author, year) pairs from GROBID's <ref type="bibr"> markers."""
    citations = {}
    body = root.find(f".//{{{TEI_NAMESPACE}}}body")
    if body is None:
        return citations

    for ref in body.iter(f"{{{TEI_NAMESPACE}}}ref"):
        if ref.get("type") != "bibr":
            continue
        marker = "".join(ref.itertext()).strip()
        if not marker:
            continue

        for author, year in _extract_author_year(marker):
            key = (_norm(author), year)
            if key not in citations:
                citations[key] = {
                    "author": author,
                    "year": year,
                    "methods": ["grobid_inline"],
                    "occurrences": 0,
                    "contexts": [],
                }
            citations[key]["occurrences"] += 1

    return citations


# =============================================================================
# Method 3: Regex
# =============================================================================

def _method_regex(text: str) -> dict:
    """Detect citations via regex in raw body text."""
    citations = {}

    for match in _PAREN_RE.finditer(text):
        full = match.group(0)
        for ay in _AY_RE.finditer(full):
            author, year = ay.group(1).strip(), ay.group(2).strip()
            key = (_norm(author), year)
            ctx = _context(text, match.start(), match.end())
            if key not in citations:
                citations[key] = {
                    "author": author, "year": year,
                    "methods": ["regex"], "occurrences": 0, "contexts": [],
                }
            citations[key]["occurrences"] += 1
            if len(citations[key]["contexts"]) < 3:
                citations[key]["contexts"].append(ctx)

    for match in _NAY_RE.finditer(text):
        author, year = match.group(1).strip(), match.group(2).strip()
        key = (_norm(author), year)
        ctx = _context(text, match.start(), match.end())
        if key not in citations:
            citations[key] = {
                "author": author, "year": year,
                "methods": ["regex"], "occurrences": 0, "contexts": [],
            }
        citations[key]["occurrences"] += 1
        if len(citations[key]["contexts"]) < 3:
            citations[key]["contexts"].append(ctx)

    return citations


# =============================================================================
# Method 4: LLM body scan
# =============================================================================

# In-memory cache: hash(paragraph_text) → list of (author, year) pairs
_llm_cache: dict[str, list[tuple[str, str]]] = {}


def _method_llm_body(paragraphs: list[dict], llm_config: dict) -> dict:
    """Send paragraphs to the LLM for citation detection, with batching and caching."""
    citations = {}
    s = _llm_settings(llm_config, model_key="detection_model")
    base_url, model, timeout, backend = s["base_url"], s["model"], s["timeout"], s["backend"]
    batch_size = max(1, llm_config.get("detection_batch_size", 1))

    # Clean and filter paragraphs
    substantive = []
    for p in paragraphs:
        text = re.sub(r"\{\{CITE:\w*\}\}", "", p.get("text", "")).strip()
        if len(text) > 50:
            substantive.append(text)

    if not substantive:
        return citations

    # Split into batches
    batches = [substantive[i:i + batch_size] for i in range(0, len(substantive), batch_size)]
    cache_hits = 0
    llm_calls  = 0

    logger.debug("LLM body scan: %d paragraphs in %d batches of up to %d (model: %s)",
                 len(substantive), len(batches), batch_size, model)

    for batch_idx, batch in enumerate(batches):
        if len(batches) > 10 and batch_idx % 10 == 0:
            logger.debug("LLM body scan: batch %d/%d (%d cache hits so far)",
                         batch_idx + 1, len(batches), cache_hits)

        hashes = [_hash_text(t) for t in batch]

        if batch_size == 1:
            # ── Single paragraph — check cache, send individually ─────────
            text = batch[0]
            h    = hashes[0]

            if h in _llm_cache:
                cache_hits += 1
                for author, year in _llm_cache[h]:
                    _add_citation(citations, author, year, text)
                continue

            llm_calls += 1
            parsed = _llm_query_array(
                base_url, model, timeout,
                _LLM_BODY_DETECT.format(text=text),
                backend=backend, max_tokens=s["max_tokens"],
                temperature=s["temperature"], seed=s["seed"],
            )
            pairs = _extract_pairs(parsed, citations, text)
            if pairs:
                _llm_cache[h] = pairs

        else:
            # ── Multi-paragraph batch — check if all cached ───────────────
            all_cached = all(h in _llm_cache for h in hashes)
            if all_cached:
                for text, h in zip(batch, hashes):
                    cache_hits += 1
                    for author, year in _llm_cache[h]:
                        _add_citation(citations, author, year, text)
                continue

            # Send all paragraphs in one prompt
            llm_calls += 1
            passages = "\n\n".join(
                f"## Passage {i+1}\n---\n{t}\n---"
                for i, t in enumerate(batch)
            )
            parsed = _llm_query_array(
                base_url, model, timeout,
                _LLM_BODY_DETECT_BATCH.format(passages=passages),
                backend=backend, max_tokens=s["max_tokens"],
                temperature=s["temperature"], seed=s["seed"],
            )
            # Use first paragraph as context text; cache result for all
            pairs = _extract_pairs(parsed, citations, batch[0])
            if pairs:
                for h in hashes:
                    if h not in _llm_cache:
                        _llm_cache[h] = pairs

    if cache_hits:
        logger.debug("LLM body scan: %d LLM calls, %d cache hits", llm_calls, cache_hits)

    return citations


def _add_citation(
    citations: dict,
    author: str,
    year: str,
    context_text: str,
    method: str = "llm_body",
) -> None:
    """Add a detected citation to the citations dict."""
    key = (_norm(author), year)
    if key not in citations:
        citations[key] = {
            "author": author, "year": year,
            "methods": [method], "occurrences": 0, "contexts": [],
        }
    citations[key]["occurrences"] += 1
    if len(citations[key]["contexts"]) < 3:
        citations[key]["contexts"].append(context_text[:200])


def _extract_pairs(
    parsed: list | None,
    citations: dict,
    context_text: str,
) -> list[tuple[str, str]]:
    """Parse LLM response array, add valid citations, return (author, year) pairs."""
    pairs = []
    if not parsed:
        return pairs
    for item in parsed:
        if not isinstance(item, dict):
            logger.debug("Skipping non-dict LLM response item: %r", item)
            continue
        author = str(item.get("first_author", "")).strip()
        year   = str(item.get("year", "")).strip()
        if not author or not re.match(r"^(19|20)\d{2}[a-c]?$", year):
            continue
        pairs.append((author, year))
        _add_citation(citations, author, year, context_text)
    return pairs


def _hash_text(text: str) -> str:
    """Hash paragraph text for caching."""
    import hashlib
    return hashlib.md5(text.encode("utf-8")).hexdigest()


# =============================================================================
# Method 5: LLM footnote extraction
# =============================================================================

def _method_llm_footnotes(
    footnotes: list[dict],
    llm_config: dict,
) -> tuple[dict, list[dict]]:
    """Extract full bibliographic metadata from footnotes via LLM."""
    citations = {}
    rich_entries = []
    s = _llm_settings(llm_config)

    for fn in footnotes:
        text = fn.get("text", "")
        if len(text) < 40:
            continue
        if not re.search(r"\b(19|20)\d{2}\b", text):
            continue

        parsed = _llm_query_array(
            s["base_url"], s["model"], s["timeout"],
            _LLM_FOOTNOTE_EXTRACT.format(text=text),
            backend=s["backend"], max_tokens=s["max_tokens"],
            temperature=s["temperature"], seed=s["seed"],
        )
        if not parsed:
            continue

        for item in parsed:
            family = str(item.get("first_author_family", "")).strip()
            given = str(item.get("first_author_given", "")).strip()
            year = str(item.get("year", "")).strip()
            title = str(item.get("title", "")).strip()

            if not family or not year:
                continue

            key = (_norm(family), year[:4])
            if key not in citations:
                citations[key] = {
                    "author": family, "year": year,
                    "methods": ["llm_footnote"], "occurrences": 0, "contexts": [],
                }
            citations[key]["occurrences"] += 1
            if len(citations[key]["contexts"]) < 3:
                citations[key]["contexts"].append(text[:200])

            # Build a rich entry with full metadata
            authors = [{"family": family, "given": given}]
            for add_auth in item.get("additional_authors", []):
                if isinstance(add_auth, dict) and add_auth.get("family"):
                    authors.append({
                        "family": add_auth["family"],
                        "given": add_auth.get("given", ""),
                    })

            rich_entry = {
                "author": authors,
                "date": year,
                "title": title,
                "entry_type": item.get("entry_type", "misc"),
                "_resolution_method": "llm_from_footnote",
                "_source_footnote": text[:300],
            }
            container = item.get("container_title", "")
            if container:
                if rich_entry["entry_type"] == "article":
                    rich_entry["journaltitle"] = container
                else:
                    rich_entry["booktitle"] = container
            vol = item.get("volume", "")
            if vol:
                rich_entry["volume"] = vol
            pages = item.get("pages", "")
            if pages:
                rich_entry["pages"] = pages
            doi = item.get("doi", "")
            if doi:
                rich_entry["doi"] = doi

            rich_entries.append(rich_entry)

    return citations, rich_entries


# =============================================================================
# Method 6: LLM bibliography re-parse from raw text
# =============================================================================

def _locate_reference_snippet(raw_refs_text: str, family: str, year: str, window: int = 200) -> str:
    """
    Best-effort recovery of the original raw text around an author+year
    mention in the full reference-list text, for use as a _source_footnote
    fallback when Method 6 extracts an author+year but fails to extract a
    title. This is not a citation parser — it is a last-resort provenance
    trail so a blank-title entry isn't completely unrecoverable, the same
    role _source_footnote already plays for Method 5 (llm_from_footnote).

    Searches for the family name followed reasonably closely by the year
    (allows a few words between, to tolerate "Family, Given (Year)" and
    "Family et al. Year" orderings) and returns a window of surrounding
    text. Returns an empty string if no confident match is found — this
    deliberately does not fall back to returning the entire reference list,
    since that would defeat the purpose of a targeted snippet and make the
    fallback no more useful than not having one.
    """
    if not raw_refs_text or not family:
        return ""

    pattern = re.compile(
        re.escape(family) + r"[^\n]{0,60}?" + re.escape(year),
        re.IGNORECASE,
    )
    m = pattern.search(raw_refs_text)
    if not m:
        return ""

    start = max(0, m.start() - window // 2)
    end = min(len(raw_refs_text), m.end() + window // 2)
    snippet = raw_refs_text[start:end].strip()
    # Collapse internal whitespace/newlines from the raw extracted text.
    return re.sub(r"\s+", " ", snippet)


def _pieces(units: list[str], size: int) -> list[str]:
    """
    Join text units (raw entries or lines) into pieces of about `size`
    characters. A unit longer than `size` (a reference list with no line
    breaks) is first cut after a full stop followed by a space.
    """
    split_units = []
    for u in units:
        while len(u) > size:
            cut = u.rfind(". ", 0, size)
            cut = cut + 1 if cut > size // 2 else size
            split_units.append(u[:cut].strip())
            u = u[cut:].strip()
        if u:
            split_units.append(u)
    out, cur, n = [], [], 0
    for u in split_units:
        if cur and n + len(u) > size:
            out.append("\n".join(cur))
            cur, n = [], 0
        cur.append(u)
        n += len(u) + 1
    if cur:
        out.append("\n".join(cur))
    return out


def _query_with_retry(template: str, text: str, s: dict, depth: int = 0) -> tuple[list, int]:
    """
    Send one piece of text; if the answer cannot be read, split the piece at
    its middle line and try each half, down to a quarter. Returns the items
    found and the number of parts that still failed.
    """
    parsed = _llm_query_array(
        s["base_url"], s["model"], s["timeout"],
        template.format(text=text),
        backend=s["backend"], max_tokens=s["max_tokens"],
        temperature=s["temperature"], seed=s["seed"],
    )
    if parsed is not None:
        return [p for p in parsed if isinstance(p, dict)], 0
    lines = text.split("\n")
    if depth < 2 and len(lines) > 1:
        mid = len(lines) // 2
        a, fa = _query_with_retry(template, "\n".join(lines[:mid]), s, depth + 1)
        b, fb = _query_with_retry(template, "\n".join(lines[mid:]), s, depth + 1)
        return a + b, fa + fb
    return [], 1


def _raw_reference_units(tei_xml: str) -> list[str]:
    """GROBID's raw string for each entry in the reference list, in order."""
    root = parse_tei_xml(tei_xml) if tei_xml else None
    if root is None:
        return []
    units = []
    for div in root.iter(f"{{{TEI_NAMESPACE}}}div"):
        if div.get("type") != "references":
            continue
        for note in div.iter(f"{{{TEI_NAMESPACE}}}note"):
            if note.get("type") == "raw_reference":
                t = " ".join("".join(note.itertext()).split())
                if t:
                    units.append(t)
    return units


def _method_llm_bib_reparse(
    raw_refs_text: str,
    llm_config: dict,
    raw_refs_units: list[str] | None = None,
) -> tuple[dict, list[dict]]:
    """
    Re-parse the raw reference list text via LLM to recover entries that
    GROBID's structured parser missed or mangled.

    The primary failure mode this addresses is page-break fragmentation:
    GROBID splits bibliography entries that span a PDF page boundary into
    two garbage <biblStruct> elements — a fragment ending mid-sentence on
    one page and a fragment beginning mid-sentence on the next. The raw
    reference text in <div type="references"> contains the original
    continuous text and is not affected by page-break boundaries.

    The reference list is sent in pieces cut between GROBID's raw entries,
    since one call over a long list runs past the answer's token limit and
    loses the end of the list. The LLM returns structured entries in the
    same format as Method 5 (LLM footnote extraction).

    Entries that duplicate something GROBID already parsed correctly are
    caught by standard deduplication in graph.py; this method adds only
    genuine gaps.

    Args:
        raw_refs_text:  Full text of the <div type="references"> element.
        llm_config:     LLM configuration dict.
        raw_refs_units: GROBID's raw string per entry, used to cut pieces
                        between entries; when empty, pieces are cut between
                        lines of raw_refs_text.

    Returns:
        Tuple of (citations dict, rich_entries list).
        citations maps (norm_author, year) → citation record.
        rich_entries contains full-metadata dicts for graph integration.
    """
    citations: dict = {}
    rich_entries: list[dict] = []

    s = _llm_settings(llm_config)

    # The list is sent in pieces of about piece_chars characters, cut between
    # GROBID's raw entries (or between lines), so a long list does not exceed
    # the answer's token limit. A piece whose answer cannot be read is split
    # in two and each half is tried again, down to a quarter.
    piece_chars = llm_config.get("detection_piece_chars", 3500)
    units = raw_refs_units or [l for l in raw_refs_text.split("\n") if l.strip()]
    parsed = []
    failed = 0
    for piece in _pieces(units, piece_chars):
        got, f = _query_with_retry(_LLM_BIB_REPARSE, piece, s)
        parsed.extend(got)
        failed += f
    if failed:
        logger.warning("LLM bibliography re-parse: %d piece(s) could not be read.", failed)

    if not parsed:
        logger.debug("LLM bibliography re-parse returned no results.")
        return citations, rich_entries

    for item in parsed:
        if not isinstance(item, dict):
            continue

        family = str(item.get("first_author_family", "")).strip()
        given = str(item.get("first_author_given", "")).strip()
        year = str(item.get("year", "")).strip()
        title = str(item.get("title", "")).strip()

        if not family or not re.match(r"^(19|20)\d{2}[a-c]?$", year):
            continue

        # Guard against the LLM extracting an author+year but no title —
        # previously these passed straight through as blank ghost entries.
        # Since a single LLM call over the whole reference-list text has no
        # per-entry provenance to fall back on, _source_footnote is set to
        # a best-effort locate-by-author-year slice of the original text
        # so a manual reviewer has something to work from later, the same
        # safety net Method 5 (llm_from_footnote) already provides. This
        # does not attempt to re-extract the title automatically — that
        # would just move the same failure one level down; it only ensures
        # the raw text survives instead of being silently discarded.
        if not title:
            snippet = _locate_reference_snippet(raw_refs_text, family, year[:4])
            logger.debug(
                "Method 6: no title extracted for %s %s — creating entry "
                "with _source_footnote fallback instead of discarding.",
                family, year[:4],
            )
            title = ""  # left blank deliberately; do not fabricate one
        else:
            snippet = ""

        key = (_norm(family), year[:4])
        if key not in citations:
            citations[key] = {
                "author": family,
                "year": year[:4],
                "methods": ["llm_bib_reparse"],
                "occurrences": 1,
                "contexts": [],
            }
        else:
            citations[key]["occurrences"] += 1

        # Build rich entry for graph integration.
        # These are marked with _resolution_method so graph.py picks them up.
        authors = [{"family": family, "given": given}]
        for add_auth in item.get("additional_authors", []):
            if isinstance(add_auth, dict) and add_auth.get("family"):
                authors.append({
                    "family": add_auth["family"],
                    "given": add_auth.get("given", ""),
                })

        rich_entry: dict = {
            "author": authors,
            "date": year[:4],
            "title": title,
            "entry_type": item.get("entry_type", "misc"),
            "_resolution_method": "llm_bib_reparse",
        }
        if snippet:
            rich_entry["_source_footnote"] = snippet

        container = item.get("container_title", "")
        if container:
            if rich_entry["entry_type"] == "article":
                rich_entry["journaltitle"] = container
            else:
                rich_entry["booktitle"] = container

        for field in ("volume", "pages", "doi"):
            val = item.get(field, "")
            if val:
                rich_entry[field] = val

        rich_entries.append(rich_entry)

    logger.info(
        "LLM bibliography re-parse: %d entries parsed from raw reference text.",
        len(rich_entries),
    )
    return citations, rich_entries


# =============================================================================
# Method 7: LLM page scan
# =============================================================================

_LLM_PAGE_SCAN = """Below is the text of one page of a scholarly paper. It may contain body text, footnotes, endnotes, a reference list, captions, running heads and publisher notices, mixed together. The last lines of the previous page come first, marked, so that an entry broken across the page break can be read whole.

## Last lines of the previous page (context only)
---
{previous}
---

## Page
---
{text}
---

List every work that the page cites, wherever the citation appears: reference list, footnotes, endnotes, body text or captions. Leave out the paper itself, websites with no author or title, and archival or museum catalogue numbers. List a work from the previous page's lines only when its entry continues on this page.

For each cited work give one JSON object with these keys:
"first_author_family", "first_author_given", "additional_authors" (a list of {{"family": ..., "given": ...}}), "year", "title", "container_title", "volume", "pages", "doi", "entry_type" (article, book, incollection, inproceedings, thesis or misc), and "short".

Set "short" to true when the page gives only a shortened reference to the work (for example "Barrett, 'Beyond War and Peace', 207-18", "Bloch, 1962, I, 247", "(Smith 2008: 45)", "op. cit.", "wie Anm. 14"), and false when it gives the full publication details. Leave out "ibid." and similar references with no author.
Names may be written given name first ("Ian Wood"); always split them into family and given names. Editors count as authors only when the work has no author. Use "" for anything the page does not give. "pages" holds the page range of the work itself, not the page cited.

Respond ONLY with a JSON array, and [] if the page cites nothing.
/no_think"""

_STOP_TITLE = set(
    "the a an and of in on at to for from with by der die das des den dem ein eine und von zu im am "
    "le la les l de du et en og i pa av och om til af fra".split()
)


def _title_words(t: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", unidecode(str(t or "")).lower())
            if w not in _STOP_TITLE and len(w) > 1]


def _first_family(item: dict) -> str:
    """First surname only: 'BEMMANN – VOß' -> bemmann, 'Walton Rogers' -> waltonrogers."""
    fam = re.split(r"\s+[–—-]\s+|/|;|&|\band\b", str(item.get("first_author_family") or ""))[0]
    return _norm(fam)


def _near(a: str, b: str) -> bool:
    """Same surname, allowing one letter's difference in names of five letters or more."""
    if not a or not b:
        return False
    if a == b:
        return True
    if min(len(a), len(b)) < 5 or abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    return any(b[:i] + b[i + 1:] == a for i in range(len(b)))


def _short_matches_full(short: dict, full: dict) -> bool:
    """
    A short reference matches a full one by the same first author when most
    content words of its title are in the full title; with no title, when
    the years agree; with neither, on the surname alone.
    """
    if not _near(_first_family(short), _first_family(full)):
        return False
    st, ft = _title_words(short.get("title")), set(_title_words(full.get("title")))
    if st:
        return sum(w in ft for w in st) >= max(1, round(len(st) * 0.8))
    ys, yf = str(short.get("year") or "")[:4], str(full.get("year") or "")[:4]
    if ys:
        return ys == yf
    return True


def _method_llm_page_scan(
    page_texts: list[str],
    llm_config: dict,
) -> tuple[dict, list[dict], dict]:
    """
    Send every page to the LLM and collect every work it cites, full or
    short, wherever the citation sits. This method does not depend on GROBID
    finding a reference section or footnotes, so it covers reference lists,
    footnotes, endnotes and captions in any layout the same way.

    Full references are kept once each. A short reference that matches a
    full one is counted as matched; one that matches nothing keeps its
    author and year, which reach the graph through the citations dict, the
    same path as in-text citations. The share of short references matched
    is returned as a measure of how complete the full references are.

    Returns:
        (citations, rich_entries, stats)
    """
    citations: dict = {}
    rich_entries: list[dict] = []
    s = _llm_settings(llm_config)
    context_lines = llm_config.get("page_scan_context_lines", 6)

    full, short, seen = [], [], set()
    failed_pages = 0
    for i, text in enumerate(page_texts):
        if not text or not text.strip():
            continue
        prev_lines = [l for l in (page_texts[i - 1] if i else "").split("\n") if l.strip()]
        previous = "\n".join(prev_lines[-context_lines:]) if prev_lines else "(none)"
        prompt_template = _LLM_PAGE_SCAN.replace("{previous}", previous.replace("{", "{{").replace("}", "}}"))
        items, failed = _query_with_retry(prompt_template, text, s)
        failed_pages += 1 if failed else 0
        for item in items:
            item["_page"] = i + 1
            if item.get("short"):
                short.append(item)
                continue
            key = (_first_family(item), str(item.get("year", ""))[:4], _norm(str(item.get("title", ""))[:40]))
            if key not in seen:
                seen.add(key)
                full.append(item)

    unmatched = [x for x in short if not any(_short_matches_full(x, f) for f in full)]
    seen_u, short_only = set(), []
    for x in unmatched:
        key = (_first_family(x), str(x.get("year", ""))[:4], " ".join(_title_words(x.get("title")))[:30])
        if key not in seen_u:
            seen_u.add(key)
            short_only.append(x)

    for item in full + short_only:
        family = str(item.get("first_author_family", "")).strip()
        given = str(item.get("first_author_given", "")).strip()
        year = str(item.get("year", "")).strip()[:4]
        if family and re.match(r"^(19|20)\d{2}$", year):
            key = (_norm(family), year)
            if key not in citations:
                citations[key] = {"author": family, "year": year, "methods": ["llm_page_scan"],
                                  "occurrences": 0, "contexts": []}
            citations[key]["occurrences"] += 1
        # A short reference with no full match carries only an author and a
        # year; it goes into the graph through the citations dict, the same
        # path as in-text citations (author-year match, then the resolver),
        # so it does not become a separate title-less entry.
        if not family or item.get("short"):
            continue
        authors = [{"family": family, "given": given}]
        for add in item.get("additional_authors", []) or []:
            if isinstance(add, dict) and add.get("family"):
                authors.append({"family": add["family"], "given": add.get("given", "")})
        rich = {
            "author": authors,
            "date": year,
            "title": str(item.get("title", "")).strip(),
            "entry_type": item.get("entry_type", "misc") or "misc",
            "_resolution_method": "llm_page_scan",
            "_source_page": item.get("_page"),
        }
        container = item.get("container_title", "")
        if container:
            rich["journaltitle" if rich["entry_type"] == "article" else "booktitle"] = container
        for field in ("volume", "pages", "doi"):
            if item.get(field):
                rich[field] = item[field]
        rich_entries.append(rich)

    stats = {
        "pages": sum(1 for t in page_texts if t and t.strip()),
        "failed_pages": failed_pages,
        "full": len(full),
        "short": len(short),
        "short_matched": len(short) - len(unmatched),
        "short_only": len(short_only),
        "short_coverage": round(1 - len(unmatched) / len(short), 3) if short else None,
    }
    return citations, rich_entries, stats


# =============================================================================
# Completeness: in-text citations against extracted entries
# =============================================================================

def _intext_coverage(intext: dict, rich_entries: list[dict]) -> tuple[float | None, list[str]]:
    """
    Share of in-text citations (author, year) that match an extracted entry
    by any of its authors' surnames and the year, allowing one letter's
    difference in surnames of five letters or more. Returns the share and
    the citations not matched.
    """
    names_by_year: dict[str, set[str]] = {}
    for e in rich_entries:
        y = _extract_year(str(e.get("date", "")))
        if not y:
            continue
        for a in e.get("author", []) or []:
            fam = a.get("family", "") if isinstance(a, dict) else str(a)
            names_by_year.setdefault(y, set()).add(_norm(fam))
            for w in str(fam).split():
                names_by_year[y].add(_norm(w))
    missing = []
    for (author, year), info in intext.items():
        names = names_by_year.get(year[:4], set())
        if author in names or any(_near(author, n) for n in names):
            continue
        missing.append(f"{info.get('author', author)} {year[:4]}")
    if not intext:
        return None, []
    return round(1 - len(missing) / len(intext), 3), sorted(missing)


# =============================================================================
# Merge
# =============================================================================

def _merge_all(*method_results: tuple[str, dict]) -> dict:
    """Merge citation dicts from all methods into one deduplicated dict."""
    merged = {}

    for method_name, cites in method_results:
        for key, info in cites.items():
            # Normalize key
            norm_key = (_norm(key[0]), key[1][:4])

            if norm_key not in merged:
                merged[norm_key] = {
                    "author": info.get("author", key[0]),
                    "year": key[1][:4],
                    "methods": [],
                    "occurrences": 0,
                    "contexts": [],
                }

            if method_name not in merged[norm_key]["methods"]:
                merged[norm_key]["methods"].append(method_name)

            merged[norm_key]["occurrences"] += info.get("occurrences", 1)

            for ctx in info.get("contexts", []):
                if len(merged[norm_key]["contexts"]) < 5 and ctx not in merged[norm_key]["contexts"]:
                    merged[norm_key]["contexts"].append(ctx)

    return merged


# =============================================================================
# Helpers
# =============================================================================

def _norm(author: str) -> str:
    """Normalise author surname — delegates to utils.norm_author."""
    return norm_author(author)


def _extract_year(date_str: str) -> str:
    """Extract 4-digit year — delegates to utils.extract_year."""
    return extract_year(date_str)


def _extract_author_year(text: str) -> list[tuple[str, str]]:
    """Extract (author, year) pairs from citation marker text."""
    pairs = []
    for m in _AY_RE.finditer(text):
        pairs.append((m.group(1).strip(), m.group(2).strip()))
    if not pairs:
        for m in _NAY_RE.finditer(text):
            pairs.append((m.group(1).strip(), m.group(2).strip()))
    return pairs


def _context(text: str, start: int, end: int, window: int = 100) -> str:
    """Extract surrounding context for a regex match."""
    s = max(0, start - window)
    e = min(len(text), end + window)
    ctx = text[s:e].strip()
    if s > 0:
        ctx = "..." + ctx
    if e < len(text):
        ctx += "..."
    return ctx


def _llm_settings(llm_config: dict, model_key: str = "model") -> dict:
    """Settings shared by every detection call (see utils.llm_settings)."""
    return llm_settings(llm_config, model_key=model_key)


def _llm_query_array(
    base_url: str, model: str, timeout: int, prompt: str,
    backend: str = "ollama",
    max_tokens: int = 8192,
    temperature: float = 0.0,
    seed: int | None = 42,
) -> list | None:
    """Send a prompt through utils.llm_request (cached) and read a JSON array."""
    answer = llm_request(prompt, base_url, model, backend=backend, timeout=timeout,
                         max_tokens=max_tokens, temperature=temperature, seed=seed)
    return parse_llm_json(answer, list)
