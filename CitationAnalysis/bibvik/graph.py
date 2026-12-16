"""
bibvik.graph — Multi-generational citation graph builder.

Assembles detection results from detector.py and resolution results from
resolver.py into a unified bibliography with generational tracking,
deduplication, and Zotero-assisted matching.

The graph is the central data structure: a dict mapping citekeys to
bibliographic records, where each record tracks who cites it, what
generation it belongs to, and how it was detected/resolved.
"""

import logging
import re
from pathlib import Path

from tqdm import tqdm

from .utils import generate_citekey, reset_citekey_registry, collect_pdfs, write_json, extract_year, norm_author
from .grobid_client import GrobidClient
from .tei_parser import parse_tei_references, parse_tei_body, parse_tei_header, parse_tei_footnotes, detect_language
from .detector import detect_all_citations
from .resolver import resolve_citations
from .normalize import normalize_entry
from .enricher import enrich_entry as _enrich_entry

logger = logging.getLogger(__name__)


# =============================================================================
# Module-level helpers
# =============================================================================

# Cyrillic → Latin transliteration using domovyk (ALA-LC standard).
# Falls back to a hand-rolled table if domovyk is not installed.
# Used for cross-script duplicate detection in _find_duplicate().
_TRANSLIT_CACHE: dict[str, str] = {}

try:
    from domovyk import translit as _domovyk_translit
    _DOMOVYK_AVAILABLE = True
except ImportError:
    _DOMOVYK_AVAILABLE = False

# Fallback hand-rolled ALA-LC table (Russian/Ukrainian/Bulgarian basics)
_CYRILLIC_TO_LATIN = str.maketrans({
    'а': 'a',  'б': 'b',  'в': 'v',  'г': 'g',  'д': 'd',
    'е': 'e',  'ё': 'yo', 'ж': 'zh', 'з': 'z',  'и': 'i',
    'й': 'i',  'к': 'k',  'л': 'l',  'м': 'm',  'н': 'n',
    'о': 'o',  'п': 'p',  'р': 'r',  'с': 's',  'т': 't',
    'у': 'u',  'ф': 'f',  'х': 'kh', 'ц': 'ts', 'ч': 'ch',
    'ш': 'sh', 'щ': 'shch', 'ъ': '', 'ы': 'y',  'ь': '',
    'э': 'e',  'ю': 'iu', 'я': 'ia',
    'є': 'ie', 'і': 'i',  'ї': 'i',  'ґ': 'g',
})


_CYRILLIC = re.compile(r"[\u0400-\u04ff]")


def _transliterate_author(name: str) -> str:
    """Transliterate a Cyrillic family name to Latin using ALA-LC via domovyk.
    Falls back to hand-rolled table if domovyk is not installed."""
    if not name:
        return ""
    if name in _TRANSLIT_CACHE:
        return _TRANSLIT_CACHE[name]

    if _DOMOVYK_AVAILABLE:
        try:
            result = _domovyk_translit.transliterate(name.lower(), 'rus')
        except Exception:
            try:
                result = _domovyk_translit.transliterate(name.lower(), 'ukr')
            except Exception:
                result = name.lower().translate(_CYRILLIC_TO_LATIN)
    else:
        result = name.lower().translate(_CYRILLIC_TO_LATIN)

    result = re.sub(r"[^a-z]", "", result)
    _TRANSLIT_CACHE[name] = result
    return result


# Known lowercase particles that legitimately begin author surnames.
# Used by _is_reconstructible to avoid false-positives on entries like
# "von Carnap-Bornheim" or "de Vries".
_LOWERCASE_PARTICLES = {
    "von", "van", "de", "di", "el", "al-", "la", "le", "du", "des",
    "den", "der", "das", "ten", "ter", "op", "af", "av",
}

# Catalogue/findspot cross-reference pattern.
# Matches parenthetical citations of the form (Author Year, page),
# (Author Year Kat-Nr), (Author Year Taf), (Author Year ff.), etc.
# Used by _is_reconstructible to detect artefact catalogue records that
# GROBID absorbed as bibliography entries.
_CATALOGUE_PARENS_RE = re.compile(
    r"\([^)]*\b(?:19|20)\d{2}\b[^)]*,\s*\d"   # (... Year ..., digit — page ref
    r"|\([^)]*\b(?:19|20)\d{2}\b[^)]*Kat"      # (... Year ... Kat — catalogue no.
    r"|\([^)]*\b(?:19|20)\d{2}\b[^)]*Taf"      # (... Year ... Taf — plate ref
    r"|\([^)]*\b(?:19|20)\d{2}\b[^)]*ff\."     # (... Year ... ff. — page range
    r"|\([^)]*\b(?:19|20)\d{2}\b[^)]*Abb"      # (... Year ... Abb — figure ref
)

# Dash-prefix same-author abbreviation pattern.
# In Scandinavian scholarly publishing, a bibliography entry starting with
# "- " or "--" followed by a year indicates the same author as the preceding
# entry. GROBID parses these as standalone entries with no author field.
# They should be suppressed — the author is implicit and cannot be recovered
# without context from the surrounding bibliography.
_DASH_PREFIX_RE = re.compile(r"^--?\s*(?:19|20)\d{2}")

# Shorthand back-reference pattern.
# Matches raw citations of the form "Author Year" or "Author/Author Year"
# (optionally with a lowercase letter suffix on the year), with nothing else.
# These are cross-reference pointers to entries already in the bibliography,
# not standalone references.
_SHORTHAND_RE = re.compile(
    r"^[A-Z][^\s/,]+(?:/[A-Z][^\s/,]+)?\s+(?:19|20)\d{2}[a-c]?\s*$"
)


def _is_reconstructible(ref: dict) -> bool:
    """
    Check whether a normalized GROBID-derived entry is reconstructible as a
    minimal Chicago author-date citation.

    A legitimate bibliographic reference in any citation style used in this
    corpus must contain at minimum:
    - A year (4-digit publication date)
    - A title (non-empty, not obviously body text or a figure caption)
    - An author with a family name, OR an editor with a family name (for
      edited volumes where no personal author is listed)

    Entries that fail this check are structurally incomplete and are almost
    certainly GROBID parsing failures: page-break fragments (missing author
    and/or year because those fields appeared on the preceding page),
    absorbed body text, figure captions, publisher notes, or catalogue
    entries. When an LLM is configured, Method 6 will recover the correct
    version of any legitimate reference that was lost this way.

    Entry-type-specific requirements:
    - article:       author, year, title
    - book:          author OR editor, year, title
    - incollection:  author, year, title
    - inproceedings: author, year, title
    - thesis:        author, year, title
    - misc:          author OR title, year  (most permissive — catch-all type)

    The _raw_citation field is used as an additional check: if the raw string
    starts mid-word (lowercase start that is not a known particle), the entry
    is a page-break fragment regardless of what parsed fields were extracted.

    Returns True if the entry is reconstructible (should be kept),
    False if it should be skipped.
    """
    entry_type = ref.get("entry_type", "misc")
    authors    = ref.get("author", [])
    editors    = ref.get("editor", [])
    year       = ref.get("year", "") or _extract_year(ref.get("date", ""))
    title      = (ref.get("title") or "").strip()
    raw        = (ref.get("_raw_citation") or "").strip()

    has_author  = any(a.get("family", "").strip() for a in authors)
    has_editor  = any(e.get("family", "").strip() for e in editors)
    has_year    = bool(year)
    has_title   = bool(title)

    # ── Pre-checks on raw citation content ───────────────────────────────────

    # Raw citation starts mid-word: page-break fragment.
    # A lowercase start that is not a known particle is a reliable signal
    # that we are reading the continuation of a word broken across a page.
    if raw and raw[0].islower():
        first_word = raw.split()[0].rstrip(".,;:") if raw.split() else ""
        if first_word.lower() not in _LOWERCASE_PARTICLES:
            logger.debug(
                "Skipping mid-word fragment: %s", repr(raw[:80])
            )
            return False

    # Catalogue/findspot entry: year appears only inside a parenthetical
    # cross-reference of the form (Author Year, page), (Author Year Kat-Nr),
    # etc. These are artefact catalogue records that GROBID absorbed as
    # bibliography entries. The actual referenced work (e.g. Pedersen 1995)
    # already exists in the bibliography under its own citekey.
    if raw and year:
        raw_no_parens = re.sub(r"\([^)]*\)", "", raw)
        year_standalone = bool(re.search(rf"\b{re.escape(year)}\b", raw_no_parens))
        if not year_standalone and _CATALOGUE_PARENS_RE.search(raw):
            logger.debug(
                "Skipping catalogue/findspot entry (year only in cross-reference): %s",
                repr(raw[:80]),
            )
            return False

    # Shorthand back-reference: raw citation is just "Author Year" or
    # "Author/Author Year" with nothing else — a cross-reference pointer
    # to another entry already in the bibliography, not a standalone reference.
    if raw and _SHORTHAND_RE.match(raw):
        logger.debug(
            "Skipping shorthand back-reference: %s", repr(raw[:80])
        )
        return False

# Dash-prefix same-author abbreviation: raw citation starts with "- " or
    # "--" followed by a year. These are Scandinavian scholarly bibliography
    # conventions where the dash indicates the same author as the preceding
    # entry. The author is implicit and cannot be recovered without context.
    if raw and _DASH_PREFIX_RE.match(raw):
        logger.debug(
            "Skipping dash-prefix same-author entry: %s", repr(raw[:80])
        )
        return False

    # Page-reference shorthand: a very short raw citation that is only a
    # page reference — not a standalone bibliography entry.
    # Only suppressed when the entry also has no title — legitimate short
    # journal citations (e.g. "Nielsen 2012. Skalk 2012(2):3-6") have titles.
    # e.g. "Enoksen 1999, s. 58", "Institution, Washington, 1989:111-7"
    if raw and not has_title and len(raw) < 60:
        if re.search(r"\bs\.\s*\d+|\bpp?\.\s*\d+|:\d+-\d+|,\s*\d+\s*$", raw):
            logger.debug(
                "Skipping page-reference shorthand: %s", repr(raw[:80])
            )
            return False

    # Editorial/discursive shorthand: raw starts with a known editorial
    # abbreviation used in footnotes and German/Scandinavian bibliography
    # sections to introduce cross-references rather than standalone entries.
    _EDITORIAL_PREFIXES = re.compile(
        r"^(?:Siehe|Vgl\.|Cf\.|cf\.|Nach|See also|op\. cit|ibid|Ibid|ebd\.|s\.\s*auch)\b",
        re.IGNORECASE,
    )
    if raw and _EDITORIAL_PREFIXES.match(raw):
        logger.debug(
            "Skipping editorial shorthand: %s", repr(raw[:80])
        )
        return False

    # Entry-type-specific reconstruction checks.
    if entry_type == "article":
        if not (has_author and has_year and has_title):
            logger.debug(
                "Skipping non-reconstructible article (missing %s): %s",
                ", ".join(f for f, v in [("author", has_author), ("year", has_year), ("title", has_title)] if not v),
                repr(raw[:80]),
            )
            return False

    elif entry_type == "book":
        if not ((has_author or has_editor) and has_year and has_title):
            logger.debug(
                "Skipping non-reconstructible book (missing %s): %s",
                ", ".join(f for f, v in [("author/editor", has_author or has_editor), ("year", has_year), ("title", has_title)] if not v),
                repr(raw[:80]),
            )
            return False

    elif entry_type in ("incollection", "inproceedings", "thesis"):
        if not (has_author and has_year and has_title):
            logger.debug(
                "Skipping non-reconstructible %s (missing %s): %s",
                entry_type,
                ", ".join(f for f, v in [("author", has_author), ("year", has_year), ("title", has_title)] if not v),
                repr(raw[:80]),
            )
            return False

    else:  # misc and unknown types — most permissive
        if not (has_year and (has_author or has_title)):
            logger.debug(
                "Skipping non-reconstructible misc entry (missing %s): %s",
                ", ".join(f for f, v in [("year", has_year), ("author or title", has_author or has_title)] if not v),
                repr(raw[:80]),
            )
            return False

    return True


class CitationGraph:
    """
    Build and manage a multi-generational citation graph.

    The graph is stored as a dict mapping citekeys to biblatex records.
    Each record includes cited_by, generation, and resolution provenance.
    """

    def __init__(
        self,
        grobid: GrobidClient,
        tei_dir: str | Path = "./output/tei",
        zotero_map: dict[str, dict] | None = None,
        output_dir: str | Path | None = None,
        ocr_config: dict | None = None,
        pdf_links: dict[str, str] | None = None,
    ):
        self.grobid = grobid
        self.tei_dir = Path(tei_dir)
        self.zotero_map = zotero_map or {}
        self.output_dir = Path(output_dir) if output_dir else self.tei_dir.parent
        self.ocr_config = ocr_config or {}
        self.grobid.ocr_config = self.ocr_config
        # {pdf filename: citekey} from the --link-pdfs stage, or None
        self.pdf_links: dict[str, str] | None = pdf_links
        # {book pdf: [chapter citekeys]} from the --link-pdfs stage, and the
        # references read from each book's bibliography, by chapter citekey
        self.book_links: dict[str, list[str]] = {}
        self.book_refs: dict[str, list[dict]] = {}
        # Lookup for _find_duplicate during integration (see _dup_index_build)
        self._dup_idx = None
        self._dup_pos: dict[str, int] = {}

        self.bibliography: dict[str, dict] = {}
        self.grobid_map: dict[tuple[str, str], str] = {}
        self.processed_papers: dict[str, dict] = {}
        self.seed_citekey: str | None = None
        self._seed_pdf_name: str = ""

    # =========================================================================
    # Seed paper
    # =========================================================================

    def process_seed_paper(
        self,
        pdf_path: str | Path,
        llm_config: dict | None = None,
        email: str = "",
        phase_callback=None,
        seed_bibliography: list[dict] | None = None,
    ) -> dict | None:
        """
        Process the seed paper: extract references, detect citations,
        resolve unmatched, build the initial bibliography.

        With seed_bibliography (rows from linker.load_seed_bibliography), the
        F1 entries come from that file with its citekeys as given, and GROBID's
        parse of the seed's reference list only maps GROBID ids to them. A
        curated reference list of the seed paper is the one input the graph
        rests on, so a parse error there would propagate to every later stage.
        """
        pdf_path = Path(pdf_path)
        self._seed_pdf_name = pdf_path.name
        logger.info("Processing seed paper: %s", pdf_path.name)

        reset_citekey_registry()

        # GROBID extraction
        logger.info("  Sending to GROBID (this may take 30–60 seconds)...")
        if phase_callback:
            phase_callback(event="grobid_start", citekey=pdf_path.stem[:20])
        _t0 = __import__('time').time()
        tei_xml = self.grobid.process_fulltext(pdf_path)
        if phase_callback:
            phase_callback(event="grobid_done", citekey=pdf_path.stem[:20], elapsed=__import__('time').time() - _t0)
        if tei_xml is None:
            logger.error("GROBID failed on seed paper.")
            return None

        # Save TEI
        self.tei_dir.mkdir(parents=True, exist_ok=True)
        tei_path = self.tei_dir / f"{pdf_path.stem}.tei.xml"
        tei_path.write_text(tei_xml, encoding="utf-8")

        # Parse
        logger.info("  Parsing TEI-XML...")
        header = parse_tei_header(tei_xml)
        grobid_refs = parse_tei_references(tei_xml)
        paragraphs = parse_tei_body(tei_xml)

        logger.info("  GROBID found %d bibliography entries, %d paragraphs", len(grobid_refs), len(paragraphs))

        # Add seed paper itself
        seed_authors = header.get("author", [])
        seed_year = _extract_year(header.get("date", ""))
        self.seed_citekey = generate_citekey(seed_authors, seed_year)

        self.bibliography[self.seed_citekey] = {
            "citekey": self.seed_citekey,
            "entry_type": "article",
            "title": header.get("title", ""),
            "author": seed_authors,
            "date": header.get("date", ""),
            "year": seed_year,
            "abstract": header.get("abstract", ""),
            "doi": header.get("doi", ""),
            "generation": "P",
            "cited_by": [],
            "_source_pdf": pdf_path.name,
            "language": detect_language(paragraphs),
        }

        if seed_bibliography:
            for row in seed_bibliography:
                e = _seed_row_to_entry(row, self.seed_citekey, pdf_path.name)
                if self.seed_citekey:
                    _add_citation_text(e, self.seed_citekey, "seed_bibliography", _reference_text(e))
                self.bibliography[row["citekey"]] = e
            for ref in grobid_refs:
                ref = normalize_entry(dict(ref, generation="F1"))
                match = self._find_duplicate(ref)
                gid = ref.get("_grobid_id", "")
                if match and gid:
                    self.grobid_map[(pdf_path.name, gid)] = match
            logger.info("  Seed bibliography: %d entries from file", len(seed_bibliography))
            grobid_for_f1 = []
        else:
            grobid_for_f1 = grobid_refs

        # Add GROBID bibliography entries as F1
        for ref in grobid_for_f1:
            ref["generation"] = "F1"
            ref["cited_by"] = [self.seed_citekey]
            ref["_source_pdf"] = pdf_path.name
            ref = normalize_entry(ref)

            # Skip entries that cannot be reconstructed as a minimal citation.
            # Unconditional — empty GROBID entries should never enter the
            # bibliography regardless of LLM availability. Checked before
            # citekey generation so rejected entries don't consume a
            # disambiguation slot in the citekey registry (a slot consumed
            # by a discarded entry would leave a permanent gap in a later,
            # real entry's a/b/c suffix numbering).
            if not _is_reconstructible(ref):
                continue

            authors = ref.get("author", [])
            editors = ref.get("editor", [])
            year = _extract_year(ref.get("date", ""))
            citekey = generate_citekey(authors, year, editors=editors)
            ref["citekey"] = citekey

            existing = self._find_duplicate(ref)
            if existing:
                self._merge_into(existing, ref)
                citekey = existing
            else:
                self.bibliography[citekey] = ref

            gid = ref.get("_grobid_id", "")
            if gid:
                self.grobid_map[(pdf_path.name, gid)] = citekey

        # Run all detection methods
        logger.info("  Running citation detection...")
        if phase_callback:
            phase_callback(event="llm_body_start", citekey=self.seed_citekey)
        _t0 = __import__('time').time()
        detection = detect_all_citations(
            tei_xml=tei_xml,
            source_pdf=pdf_path.name,
            llm_config=llm_config,
            grobid_refs=grobid_refs,
            paragraphs=paragraphs,
        )
        if phase_callback:
            phase_callback(event="llm_body_done", citekey=self.seed_citekey, elapsed=__import__('time').time() - _t0)
        mc = detection["method_counts"]
        logger.info("  Detection complete: %d unique citations found across all methods",
                     mc["merged_total"])
        logger.info("    reference list: %d  |  inline markers: %d  |  "
                     "text patterns: %d  |  LLM (body): %d  |  LLM (footnotes): %d",
                     mc["reference_list"], mc["inline_markers"],
                     mc["text_patterns"], mc["llm_body_scan"], mc["llm_footnotes"])

        # Integrate detected citations. With a seed bibliography file, every
        # F1 entry is already cited by the seed, so detection adds nothing.
        unmatched = {}
        if seed_bibliography:
            detection = dict(detection, citations={}, rich_entries=[])
        for key, info in detection["citations"].items():
            existing_ck = self._find_by_author_year(key[0], key[1])
            if existing_ck:
                self._add_cited_by(existing_ck, self.seed_citekey)
            else:
                unmatched[key] = info

        # Integrate rich entries from footnotes
        n_fn = 0
        for rich in detection.get("rich_entries", []):
            if not rich.get("_resolution_method"):
                continue  # Skip GROBID bib entries (already added)
            authors = rich.get("author", [])
            editors = rich.get("editor", [])
            year = _extract_year(rich.get("date", ""))
            if not authors or not year:
                continue
            citekey = generate_citekey(authors, year, editors=editors)
            rich["citekey"] = citekey
            rich["generation"] = "F1"
            rich["cited_by"] = [self.seed_citekey]
            rich["_source_pdf"] = pdf_path.name
            rich = normalize_entry(rich)
            existing = self._find_duplicate(rich)
            if not existing:
                self.bibliography[citekey] = rich
                n_fn += 1

        if n_fn:
            logger.info("  Added %d entries from footnotes", n_fn)

        # Resolve remaining unmatched
        if unmatched:
            logger.info("  Resolving %d unmatched citations (CrossRef + LLM)...", len(unmatched))
            if phase_callback:
                phase_callback(event="resolve_start", citekey=self.seed_citekey)
            _t0 = __import__('time').time()
            resolved = resolve_citations(unmatched, email=email, llm_config=llm_config)
            if phase_callback:
                phase_callback(event="resolve_done", citekey=self.seed_citekey, elapsed=__import__('time').time() - _t0)
            for record in resolved:
                if record.get("_resolution_method") == "stub" and not record.get("title"):
                    continue  # Skip empty stubs
                authors = record.get("author", [])
                editors = record.get("editor", [])
                year = _extract_year(record.get("date", ""))
                citekey = generate_citekey(authors, year, editors=editors)
                record["citekey"] = citekey
                record["generation"] = "F1"
                record["cited_by"] = [self.seed_citekey]
                record["_source_pdf"] = pdf_path.name
                record = normalize_entry(record)
                existing = self._find_duplicate(record)
                if not existing:
                    self.bibliography[citekey] = record

        # Store processed data. TEI-XML is saved to disk at output/tei/;
        # it is not stored in memory or serialised into the graph state.
        self.processed_papers[pdf_path.name] = {
            "header": header,
            "references": grobid_refs,
            "paragraphs": paragraphs,
            "source_pdf": pdf_path.name,
            "language": detect_language(paragraphs),
            "grobid_id_to_citekey": {
                gid: ck for (pdf, gid), ck in self.grobid_map.items()
                if pdf == pdf_path.name
            },
            "detection": detection["method_counts"],
        }

        logger.info("  Bibliography: %d entries", len(self.bibliography))
        return self.processed_papers[pdf_path.name]

    # =========================================================================
    # F1 papers
    # =========================================================================

    def process_f1_papers(
        self,
        f1_dir: str | Path,
        seed_pdf_path: str | Path | None = None,
        limit: int | None = None,
        llm_config: dict | None = None,
        email: str = "",
        progress_callback=None,
        start_callback=None,
        phase_callback=None,
    ) -> dict[str, bool]:
        """Process F1 PDFs and integrate their citations as F2.

        Two phases. Extraction (GROBID, page text, all detection methods) runs
        in parallel, one worker per LLM endpoint, and each paper's result is
        cached in output/detections/. Integration into the bibliography then
        runs one paper at a time in filename order, so citekeys, merges and
        edges come out the same on every run whatever order extraction
        finished in. After the last paper, citations that matched no entry
        are matched against the whole bibliography (resolve_unmatched).
        """
        import time as _time
        import threading
        import queue as _queue

        pdfs = collect_pdfs(f1_dir, exclude=seed_pdf_path)
        if limit and limit < len(pdfs):
            logger.info("Limiting to %d of %d F1 PDFs.", limit, len(pdfs))
            pdfs = pdfs[:limit]

        if self.pdf_links is not None:
            unlinked = [p.name for p in pdfs if p.name not in self.pdf_links]
            if unlinked:
                logger.info("Skipping %d PDFs with no link in pdf_links.csv: %s",
                            len(unlinked), ", ".join(unlinked))
            pdfs = [p for p in pdfs if p.name in self.pdf_links]

        already = [p for p in pdfs if p.name in self.processed_papers]
        remaining = [p for p in pdfs if p.name not in self.processed_papers]
        if already:
            logger.info("%d of %d PDFs already processed (cached). Processing %d remaining.",
                        len(already), len(pdfs), len(remaining))
        total = len(pdfs)
        results = {p.name: True for p in already}

        llm_urls: list[str] = []
        if llm_config:
            llm_urls.append(llm_config.get("base_url", ""))
            llm_urls.extend(u for u in llm_config.get("extra_urls", []) if u)
        n_workers = max(1, len(llm_urls))

        # ── Phase 1: extraction, in parallel ─────────────────────────────────
        todo: _queue.Queue = _queue.Queue()
        for p in remaining:
            todo.put(p)
        extracted: dict[str, dict | None] = {}
        lock = threading.Lock()

        def _worker(url: str | None):
            cfg = {**llm_config, "base_url": url} if (llm_config and url) else llm_config
            while True:
                try:
                    pdf_path = todo.get_nowait()
                except _queue.Empty:
                    return
                if start_callback:
                    start_callback(index=0, total=total, stem=pdf_path.stem)
                try:
                    ex = self._extract_one(pdf_path, llm_config=cfg, phase_callback=phase_callback)
                except KeyboardInterrupt:
                    raise
                except Exception as exc:
                    logger.error("Extraction failed for %s: %s", pdf_path.name, exc)
                    ex = None
                with lock:
                    extracted[pdf_path.name] = ex

        threads = [threading.Thread(target=_worker, args=(llm_urls[i] if llm_urls else None,), daemon=True)
                   for i in range(n_workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        if self.book_links:
            self._read_books(Path(f1_dir), llm_config, llm_urls)

        # ── Phase 2: integration, one paper at a time, in filename order ─────
        for i, pdf_path in enumerate(sorted(remaining, key=lambda p: p.name)):
            t0 = _time.time()
            ex = extracted.get(pdf_path.name)
            if ex is None:
                ok, fail_reason = False, "extraction failed"
            else:
                try:
                    ok, fail_reason = self._integrate_one(pdf_path, ex, llm_config=llm_config, email=email)
                except KeyboardInterrupt:
                    raise
                except Exception as exc:
                    logger.error("Integration failed for %s: %s", pdf_path.name, exc)
                    ok, fail_reason = False, str(exc)
            results[pdf_path.name] = ok
            if progress_callback:
                paper = self.processed_papers.get(pdf_path.name, {})
                progress_callback(
                    index=len(already) + i + 1, total=total, stem=pdf_path.stem, success=ok,
                    elapsed=_time.time() - t0, n_bib=len(paper.get("references", [])),
                    n_paragraphs=len(paper.get("paragraphs", [])), n_footnotes=None,
                    detection=paper.get("detection", {}) or {}, n_crossref=0, n_unresolved=0,
                    language=paper.get("language", ""), ocr_applied=bool(paper.get("pages_ocr")),
                    failure_reason=fail_reason if not ok else "", eta=None,
                )

        self._dup_idx = None
        self.merge_duplicates()
        self.resolve_unmatched(llm_config=llm_config)
        self.finalize_citekeys()
        return results

    def merge_duplicates(self) -> int:
        """
        Merge works stored twice (see find_duplicate_sets): the copies' edges
        and citation texts move to one entry, every reference to the dropped
        keys is rewritten, and an ambiguous citation whose candidates were all
        copies of one work becomes an edge. Returns the number of entries
        dropped.
        """
        sets = find_duplicate_sets(self.bibliography)
        ren = {}
        for ks in sets:
            gen = {"P": 0, "F1": 1}
            keep = min(ks, key=lambda k: (gen.get(self.bibliography[k].get("generation"), 2),
                                          -len(self.bibliography[k].get("cited_by") or []), k))
            for k in ks:
                if k != keep:
                    ren[k] = keep
        for old, keep in ren.items():
            e = self.bibliography.pop(old)
            self._merge_into(keep, e)
        if not ren:
            return 0
        r = lambda ck: ren.get(ck, ck)
        for e in self.bibliography.values():
            if ren.keys() & set(e.get("cited_by") or []):
                e["cited_by"] = list(dict.fromkeys(r(c) for c in e["cited_by"]))
            if e.get("_citations") and ren.keys() & e["_citations"].keys():
                merged = {}
                for c, recs in e["_citations"].items():
                    merged.setdefault(r(c), []).extend(recs)
                e["_citations"] = merged
            for fl in ("_titleless_duplicate_candidate", "_cross_script_duplicate_candidate",
                       "_near_duplicate_candidate"):
                if e.get(fl):
                    e[fl] = list(dict.fromkeys(r(c) for c in e[fl]))
        self.grobid_map = {k: r(v) for k, v in self.grobid_map.items()}
        n_edges = 0
        for paper in self.processed_papers.values():
            if paper.get("grobid_id_to_citekey"):
                paper["grobid_id_to_citekey"] = {g: r(c) for g, c in paper["grobid_id_to_citekey"].items()}
            still = []
            for a in paper.get("ambiguous", []):
                cands = list(dict.fromkeys(r(c) for c in a.get("candidates", [])))
                if len(cands) == 1 and paper.get("citekey") and cands[0] in self.bibliography:
                    self._add_cited_by(cands[0], paper["citekey"])
                    _add_citation_text(self.bibliography[cands[0]], paper["citekey"],
                                       "author-year, after merging duplicates",
                                       f"{a.get('author', '')} {a.get('year', '')}")
                    n_edges += 1
                else:
                    still.append({**a, "candidates": cands})
            paper["ambiguous"] = still
        logger.info("Duplicates: %d entries merged into %d works; %d ambiguous citations became edges.",
                    len(ren), len(sets), n_edges)
        return len(ren)

    def finalize_citekeys(self) -> dict[str, str]:
        """
        Give every work its final citekey from its own metadata (see
        utils.assign_citekeys) and rewrite every reference to the old keys.
        Keys from the seed bibliography file and the seed paper's own key stay
        as they are. Run after all papers are integrated, so a key depends on
        the set of works and never on the order they were found.
        """
        from .utils import assign_citekeys
        fixed = {ck for ck, e in self.bibliography.items()
                 if e.get("_resolution_method") == "seed_bibliography" or e.get("generation") == "P"}
        mapping = assign_citekeys(self.bibliography, fixed=fixed)
        changed = {o: n for o, n in mapping.items() if o != n}
        if not changed:
            return {}
        ren = lambda ck: changed.get(ck, ck)
        new_bib = {}
        for old, e in self.bibliography.items():
            nk = ren(old)
            e["citekey"] = nk
            if old != nk:
                e.setdefault("_provisional_citekey", old)
            e["cited_by"] = [ren(c) for c in e.get("cited_by", [])]
            if e.get("_citations"):
                e["_citations"] = {ren(c): v for c, v in e["_citations"].items()}
            for fl in ("_titleless_duplicate_candidate", "_cross_script_duplicate_candidate",
                       "_near_duplicate_candidate"):
                if e.get(fl):
                    e[fl] = [ren(c) for c in e[fl]]
            new_bib[nk] = e
        self.bibliography = new_bib
        self.grobid_map = {k: ren(v) for k, v in self.grobid_map.items()}
        self.seed_citekey = ren(self.seed_citekey) if self.seed_citekey else self.seed_citekey
        if self.pdf_links:
            self.pdf_links = {p: ren(c) for p, c in self.pdf_links.items()}
        for paper in self.processed_papers.values():
            if paper.get("citekey"):
                paper["citekey"] = ren(paper["citekey"])
            if paper.get("grobid_id_to_citekey"):
                paper["grobid_id_to_citekey"] = {g: ren(c) for g, c in paper["grobid_id_to_citekey"].items()}
            for a in paper.get("ambiguous", []):
                a["candidates"] = [ren(c) for c in a.get("candidates", [])]
        logger.info("Final citekeys: %d of %d works renamed", len(changed), len(self.bibliography))
        return changed

    # =========================================================================
    # One F1 paper: extraction (no shared state) and integration (shared state)
    # =========================================================================

    def _read_books(self, f1_dir: Path, llm_config: dict | None, llm_urls: list[str]) -> None:
        """
        Read the bibliography of every book linked to F1 chapters (see
        linker.link_books): the pages that hold a reference list go to the
        page scan (Method 7) in runs of five pages, spread over the LLM
        endpoints. The full references found become a lookup for the
        chapters' in-text citations in _integrate_one. Results are cached in
        output/books/<book>.json.
        """
        import json as _json
        from concurrent.futures import ThreadPoolExecutor
        from .pagetext import page_texts
        from .linker import reference_pages
        from .detector import _method_llm_page_scan

        for pdf, chapters in sorted(self.book_links.items()):
            cache = self.output_dir / "books" / f"{Path(pdf).stem}.json"
            if cache.exists():
                refs = _json.loads(cache.read_text(encoding="utf-8"))
            else:
                if not llm_config:
                    continue
                pages = page_texts(f1_dir / pdf, self.output_dir, self.ocr_config)["pages"]
                idx = reference_pages(pages)
                runs, run = [], []
                for i in idx:
                    if run and (i != run[-1] + 1 or len(run) == 5):
                        runs.append(run)
                        run = []
                    run.append(i)
                if run:
                    runs.append(run)
                urls = llm_urls or [llm_config.get("base_url", "")]

                def _scan(k_run):
                    k, r = k_run
                    cfg = {**llm_config, "base_url": urls[k % len(urls)]}
                    _, rich, _ = _method_llm_page_scan([pages[i] for i in r], cfg)
                    return rich

                with ThreadPoolExecutor(max_workers=len(urls)) as ex:
                    found = [e for rich in ex.map(_scan, enumerate(runs)) for e in rich]
                seen, refs = set(), []
                for e in found:
                    a = (e.get("author") or [{}])[0]
                    key = (_norm_author(a.get("family", "") if isinstance(a, dict) else ""),
                           _extract_year(e.get("date", "")), _norm_title(e.get("title", "")))
                    if key not in seen:
                        seen.add(key)
                        refs.append(e)
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_text(_json.dumps(refs, ensure_ascii=False), encoding="utf-8")
                logger.info("Book %s: %d reference pages, %d references", pdf, len(idx), len(refs))
            for ck in chapters:
                self.book_refs[ck] = refs

    def _extract_one(self, pdf_path: Path, llm_config: dict | None = None, phase_callback=None) -> dict | None:
        """
        GROBID, page text and all detection methods for one PDF. Touches no
        shared state, so it can run in parallel. The result is cached in
        output/detections/<pdf stem>.json.
        """
        import json as _json
        import time as _t
        from .pagetext import page_texts

        cache = self.output_dir / "detections" / f"{pdf_path.stem}.json"
        if cache.exists():
            return _json.loads(cache.read_text(encoding="utf-8"))

        def _fire(event: str, elapsed: float | None = None):
            if phase_callback:
                try:
                    phase_callback(event=event, citekey=pdf_path.stem[:22], elapsed=elapsed)
                except Exception:
                    pass

        pt = page_texts(pdf_path, self.output_dir, self.ocr_config)
        grobid_input = Path(pt["ocr_pdf"]) if pt.get("ocr_pdf") else pdf_path

        _fire("grobid_start")
        _t0 = _t.time()
        tei_xml = self.grobid.process_fulltext(grobid_input)
        if tei_xml is None:
            tei_xml = self.grobid.process_references_only(grobid_input)
        _fire("grobid_done", _t.time() - _t0)
        if not tei_xml:
            return None
        self.tei_dir.mkdir(parents=True, exist_ok=True)
        (self.tei_dir / f"{pdf_path.stem}.tei.xml").write_text(tei_xml, encoding="utf-8")

        header = parse_tei_header(tei_xml)
        grobid_refs = parse_tei_references(tei_xml)
        paragraphs = parse_tei_body(tei_xml)

        _fire("llm_body_start")
        _t0 = _t.time()
        detection = detect_all_citations(
            tei_xml=tei_xml, source_pdf=pdf_path.name, llm_config=llm_config,
            grobid_refs=grobid_refs, paragraphs=paragraphs, page_texts=pt["pages"],
        )
        _fire("llm_body_done", _t.time() - _t0)

        ex = {
            "header": header,
            "grobid_refs": grobid_refs,
            "paragraphs": paragraphs,
            "language": detect_language(paragraphs),
            "pages_ocr": pt.get("pages_ocr", []),
            "detection": {
                # citation keys are (author, year) tuples; stored as lists
                "citations": [[k[0], k[1], v] for k, v in detection["citations"].items()],
                "rich_entries": detection["rich_entries"],
                "method_counts": detection["method_counts"],
                "completeness": detection.get("completeness", {}),
            },
        }
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(_json.dumps(ex, ensure_ascii=False), encoding="utf-8")
        return ex

    def _integrate_one(self, pdf_path: Path, ex: dict, llm_config: dict | None = None,
                       email: str = "") -> tuple[bool, str]:
        """
        Add one paper's extracted references to the bibliography and its
        citation edges. Runs one paper at a time.

        Edges come from entries first: every reference-list, footnote,
        re-parse and page-scan entry is matched to the bibliography by
        _find_duplicate (DOI, title, author+year+title) and the paper is added
        to that entry's cited_by, so two works by one author in one year stay
        apart. Author-year citations (in-text, short references) are then
        matched only when the paper has no entry for that author and year;
        one candidate gives an edge, several are recorded as ambiguous, none
        are kept for resolve_unmatched.
        """
        header = ex["header"]
        grobid_refs = ex["grobid_refs"]
        paragraphs = ex["paragraphs"]
        det = ex["detection"]

        f1_citekey = self._match_to_existing(header, pdf_path.name)
        if f1_citekey:
            existing = self.bibliography[f1_citekey]
            if header.get("abstract") and not existing.get("abstract"):
                existing["abstract"] = header["abstract"]
            existing["_source_pdf"] = pdf_path.name
            if existing.get("generation") == "F2":
                existing["generation"] = "F1"
            if self.seed_citekey and self.seed_citekey not in existing.get("cited_by", []):
                existing.setdefault("cited_by", []).append(self.seed_citekey)
        else:
            if self.pdf_links is not None:
                logger.warning("%s has no link in pdf_links.csv; not added to the graph.", pdf_path.name)
                return False, "no PDF link"
            f1_authors = header.get("author", [])
            f1_year = _extract_year(header.get("date", ""))
            f1_citekey = generate_citekey(f1_authors, f1_year)
            self.bibliography[f1_citekey] = normalize_entry({
                "citekey": f1_citekey, "entry_type": "article", "title": header.get("title", ""),
                "author": f1_authors, "date": header.get("date", ""), "year": f1_year,
                "generation": "F1", "cited_by": [self.seed_citekey], "_source_pdf": pdf_path.name,
                "language": ex.get("language", ""),
            })

        self._dup_index_build()
        linked_keys: set[tuple[str, str]] = set()

        def _add_entry(ref: dict) -> str | None:
            ref["generation"] = "F2"
            ref["cited_by"] = [f1_citekey]
            ref["_source_pdf"] = pdf_path.name
            cite_text = _reference_text(ref)
            cite_method = ref.get("_resolution_method") or "grobid"
            cite_page = ref.get("_source_page")
            ref = normalize_entry(ref)
            authors = ref.get("author", [])
            year = _extract_year(ref.get("date", ""))
            existing = self._find_duplicate(ref)
            if existing == f1_citekey:
                return None  # the paper's own entry (a self-reference in its header or list)
            if existing:
                self._merge_into(existing, ref)
                ck = existing
            else:
                ck = self._new_citekey(authors, year, editors=ref.get("editor", []))
                ref["citekey"] = ck
                self.bibliography[ck] = ref
                # No CrossRef lookup here: one request per new work made
                # integration take hours. The --enrich stage does the lookups
                # afterwards, for the whole bibliography at once.
            self._dup_index_add(ck)
            _add_citation_text(self.bibliography[ck], f1_citekey, cite_method, cite_text, cite_page)
            if authors and year:
                linked_keys.add((_norm_author(authors[0].get("family", "")), year))
            return ck

        # GROBID reference list
        for ref in grobid_refs:
            ref = dict(ref)
            if not _is_reconstructible(normalize_entry(dict(ref, generation="F2"))):
                continue
            ck = _add_entry(ref)
            gid = ref.get("_grobid_id", "")
            if gid and ck:
                self.grobid_map[(pdf_path.name, gid)] = ck

        # Entries from footnotes, the re-parse and the page scan
        for rich in det.get("rich_entries", []):
            if not rich.get("_resolution_method"):
                continue
            if not rich.get("author") or not _extract_year(rich.get("date", "")):
                continue
            _add_entry(dict(rich))

        # Author-year citations not covered by one of this paper's entries
        unmatched, ambiguous = [], []
        for author, year, info in det.get("citations", []):
            if (author, year[:4]) in linked_keys:
                continue
            # A chapter whose book's bibliography was read: the book's list
            # says which work an author and year mean, as the chapter's own
            # list would.
            in_book = [r for r in self.book_refs.get(f1_citekey, [])
                       if _extract_year(r.get("date", "")) == year[:4]
                       and _norm_author(((r.get("author") or [{}])[0] or {}).get("family", "")) == author]
            if len(in_book) == 1:
                _add_entry(dict(in_book[0], _resolution_method="book_bibliography"))
                continue
            cands = self._candidates_by_author_year(author, year)
            cands = [c for c in cands if c != f1_citekey]
            if len(cands) == 1:
                self._add_cited_by(cands[0], f1_citekey)
                _add_citation_text(self.bibliography[cands[0]], f1_citekey,
                                   "author-year: " + "+".join(info.get("methods", [])),
                                   " | ".join((info.get("contexts") or [])[:2])
                                   or f"{info.get('author', author)} {year}")
            elif len(cands) > 1:
                ambiguous.append({"author": info.get("author", author), "year": year, "candidates": cands})
            else:
                unmatched.append({"author": info.get("author", author), "year": year,
                                  "methods": info.get("methods", []), "contexts": info.get("contexts", [])})

        self.processed_papers[pdf_path.name] = {
            "header": header,
            "references": grobid_refs,
            "paragraphs": paragraphs,
            "source_pdf": pdf_path.name,
            "language": ex.get("language", ""),
            "citekey": f1_citekey,
            "grobid_id_to_citekey": {gid: ck for (pdf, gid), ck in self.grobid_map.items() if pdf == pdf_path.name},
            "detection": det.get("method_counts", {}),
            "completeness": det.get("completeness", {}),
            "pages_ocr": ex.get("pages_ocr", []),
            "unmatched": unmatched,
            "ambiguous": ambiguous,
        }
        return True, ""

    def resolve_unmatched(self, llm_config: dict | None = None) -> dict:
        """
        After all papers are integrated, match each paper's unmatched
        author-year citations against the whole bibliography, so a work whose
        only full reference sits in a paper processed later is still found.
        One candidate gives an edge; several are recorded as ambiguous. A
        citation with no candidate becomes an author-year stub entry only
        when two or more detection methods found it (one method alone is too
        often a place name, a radiocarbon date or a word read as a name);
        otherwise it stays recorded as unmatched.
        """
        counts = {"edges": 0, "ambiguous": 0, "stubs": 0, "unmatched": 0}
        for pdf_name in sorted(self.processed_papers):
            paper = self.processed_papers[pdf_name]
            citer = paper.get("citekey")
            if not citer:
                continue
            still = []
            for u in paper.get("unmatched", []):
                cands = [c for c in self._candidates_by_author_year(_norm_author(u["author"]), u["year"])
                         if c != citer]
                if len(cands) == 1:
                    self._add_cited_by(cands[0], citer)
                    _add_citation_text(self.bibliography[cands[0]], citer,
                                       "author-year, final pass: " + "+".join(u.get("methods", [])),
                                       " | ".join((u.get("contexts") or [])[:2]) or f"{u['author']} {u['year']}")
                    counts["edges"] += 1
                elif len(cands) > 1:
                    paper.setdefault("ambiguous", []).append({**u, "candidates": cands})
                    counts["ambiguous"] += 1
                elif len(u.get("methods", [])) >= 2:
                    stub = normalize_entry({
                        "author": [{"family": u["author"], "given": ""}], "date": u["year"][:4],
                        "year": u["year"][:4], "title": "", "entry_type": "misc", "generation": "F2",
                        "cited_by": [citer], "_source_pdf": pdf_name,
                        "_resolution_method": "stub", "_detection_methods": u.get("methods", []),
                    })
                    _add_citation_text(stub, citer, "author-year stub: " + "+".join(u.get("methods", [])),
                                       " | ".join((u.get("contexts") or [])[:2]) or f"{u['author']} {u['year']}")
                    ck = self._new_citekey(stub["author"], stub["year"])
                    stub["citekey"] = ck
                    self.bibliography[ck] = stub
                    counts["stubs"] += 1
                else:
                    still.append(u)
                    counts["unmatched"] += 1
            paper["unmatched"] = still
        logger.info("Unmatched citations: %d edges added, %d ambiguous, %d stubs, %d left unmatched.",
                    counts["edges"], counts["ambiguous"], counts["stubs"], counts["unmatched"])
        return counts

    # =========================================================================
    # Matching and deduplication
    # =========================================================================

    def _dup_keys(self, e: dict) -> list[tuple]:
        """The lookup keys under which _find_duplicate can match entry e."""
        keys = []
        doi = (e.get("doi") or "").strip().lower()
        if doi:
            keys.append(("doi", doi))
        t = _norm_title(e.get("title", ""))
        if len(t) >= 10:
            keys.append(("t", t))
        au = e.get("author") or []
        if au and isinstance(au[0], dict):
            fam = au[0].get("family", "")
            y = e.get("year", "") or ""
            keys.append(("fy", _norm_author(fam), y))
            if y:
                keys.append(("ty", _transliterate_author(fam), y))
        return keys

    def _dup_index_build(self) -> None:
        """
        Index the bibliography for _find_duplicate: by DOI, by title, by
        first author and year, and by transliterated first author and year.
        Without it every lookup reads all entries, which made integration
        take most of an hour and a half. Built again for each paper; entries
        the paper adds or changes are indexed as they are written.
        """
        from collections import defaultdict
        self._dup_idx = defaultdict(set)
        self._dup_pos = {}
        for i, (ck, e) in enumerate(self.bibliography.items()):
            self._dup_pos[ck] = i
            for k in self._dup_keys(e):
                self._dup_idx[k].add(ck)

    def _dup_index_add(self, ck: str) -> None:
        if self._dup_idx is None or ck not in self.bibliography:
            return
        self._dup_pos.setdefault(ck, len(self._dup_pos))
        for k in self._dup_keys(self.bibliography[ck]):
            self._dup_idx[k].add(ck)

    def _find_duplicate(self, ref: dict) -> str | None:
        """Check if a reference already exists. Returns existing citekey or None.

        Matching strategies applied in order:
        1. DOI match
        2. Exact title match (≥20 chars)
        3. Author + year + fuzzy title (≥60% token overlap). If only one
           side has a title, auto-merges (the title fills a gap, doesn't
           adjudicate between candidates). If neither side has a title,
           flags as `_titleless_duplicate_candidate` for manual review
           instead of merging — author+year alone is not enough
           corroboration, since the same author publishing multiple works
           in one year is a common, unremarkable pattern.
        4. Cross-script: transliterated author + year match (Cyrillic ↔ Latin).
           Same one-title/no-title handling as Strategy 3.
        """
        ref_doi = (ref.get("doi") or "").strip().lower()
        ref_title = _norm_title(ref.get("title", ""))
        ref_authors = ref.get("author", [])
        ref_year = _extract_year(ref.get("date", "") or ref.get("year", ""))

        # Transliterate ref's first author for cross-script comparison
        ref_fam_raw = ref_authors[0].get("family", "") if ref_authors else ""
        ref_fam_translit = _transliterate_author(ref_fam_raw)

        if self._dup_idx is None:
            items = self.bibliography.items()
        else:
            # Only the entries one of the strategies below can match, in the
            # order the full scan would meet them, so the result is the same.
            cands = set()
            if ref_doi:
                cands |= self._dup_idx.get(("doi", ref_doi), set())
            if len(ref_title) >= 10:
                cands |= self._dup_idx.get(("t", ref_title), set())
            if ref_authors and isinstance(ref_authors[0], dict):
                cands |= self._dup_idx.get(("fy", _norm_author(ref_fam_raw), ref_year), set())
                if ref_year:
                    cands |= self._dup_idx.get(("ty", ref_fam_translit, ref_year), set())
            items = [(c, self.bibliography[c]) for c in sorted(cands, key=self._dup_pos.get)
                     if c in self.bibliography]

        for ck, existing in items:
            # 1. DOI match
            ex_doi = (existing.get("doi") or "").strip().lower()
            if ref_doi and ex_doi and ref_doi == ex_doi:
                return ck

            # 2. Exact title match (titles ≥10 chars)
            ex_title = _norm_title(existing.get("title", ""))
            if ref_title and ex_title and ref_title == ex_title and len(ref_title) >= 10:
                return ck

            # 3. Author + year + fuzzy title
            ex_year = existing.get("year", "")
            ex_authors = existing.get("author", [])
            if ref_year and ex_year and ref_year == ex_year:
                if ref_authors and ex_authors:
                    r_fam = _norm_author(ref_authors[0].get("family", ""))
                    e_fam = _norm_author(ex_authors[0].get("family", ""))
                    if r_fam and e_fam and r_fam == e_fam:
                        if ref_title and ex_title:
                            # Both titled: the titles decide. Two different
                            # titles are two works (1994a, 1994b).
                            if _token_overlap(ref_title, ex_title) >= 0.6:
                                return ck
                        elif ref_title or ex_title:
                            # Exactly one side has a title — safe to auto-merge.
                            # This covers the case where a Method 6 or enriched entry has a
                            # title and the existing GROBID entry does not: _merge_into will
                            # fill in the missing title from the incoming entry. There is no
                            # title-vs-title comparison possible here, but the side with a
                            # title corroborates that a real work exists; the merge only
                            # supplies metadata, it doesn't need to adjudicate between two
                            # candidate identities.
                            return ck
                        else:
                            # Neither side has a title — author+year alone is not enough
                            # corroboration to merge automatically. Two different works by
                            # the same author in the same year is a common real pattern
                            # (e.g. 1994a/1994b), and with no title on either side there is
                            # no way to tell them apart. Flag for manual review instead of
                            # guessing, matching the caution already used for cross-script
                            # candidates below.
                            existing.setdefault("_titleless_duplicate_candidate", [])
                            if ref.get("citekey") and ref["citekey"] not in existing["_titleless_duplicate_candidate"]:
                                existing["_titleless_duplicate_candidate"].append(ref.get("citekey", ""))

                    # 4. Cross-script: transliterate both sides and compare.
                    # Only when one of the two names is written in Cyrillic:
                    # for two Latin names this step repeated Strategy 3 with a
                    # lower bar (0.5), so two works by one author in one year
                    # merged on a half overlap ("Viking Age tar production"
                    # took the citations of "Whalebone gaming pieces").
                    ex_fam_raw = ex_authors[0].get("family", "") if ex_authors else ""
                    if ref_fam_translit and (_CYRILLIC.search(ref_fam_raw) or _CYRILLIC.search(ex_fam_raw)):
                        ex_fam_translit = _transliterate_author(ex_fam_raw)
                        if ex_fam_translit and ref_fam_translit == ex_fam_translit:
                            # Same transliterated author + year: flag as cross-script candidate
                            # and merge if titles also match or both lack titles
                            if ref_title and ex_title:
                                if _token_overlap(ref_title, ex_title) >= 0.5:
                                    return ck
                            elif ref_title or ex_title:
                                # Exactly one side has a title — safe to auto-merge, same
                                # reasoning as Strategy 3 above.
                                return ck
                            else:
                                # Neither side has a title — flag for manual review rather
                                # than guessing, same reasoning as Strategy 3 above. This
                                # was previously auto-merged on transliterated author+year
                                # alone with no corroboration.
                                existing.setdefault("_cross_script_duplicate_candidate", [])
                                if ref.get("citekey") and ref["citekey"] not in existing["_cross_script_duplicate_candidate"]:
                                    existing["_cross_script_duplicate_candidate"].append(ref.get("citekey", ""))

            # 5. No-year: same author, both missing year, high title overlap
            # Catches undated works (nd citekeys) cited multiple times with
            # slightly different title forms.
            elif not ref_year and not ex_year:
                if ref_authors and ex_authors:
                    r_fam = _norm_author(ref_authors[0].get("family", ""))
                    e_fam = _norm_author(ex_authors[0].get("family", ""))
                    if r_fam and e_fam and r_fam == e_fam:
                        if ref_title and ex_title and _token_overlap(ref_title, ex_title) >= 0.85:
                            return ck

        return None

    def _find_by_author_year(self, author_norm: str, year: str) -> str | None:
        """Find a bibliography entry by normalized author + year.

        Matching rules (in order of strictness):
        1. Exact match on normalized family name
        2. One name is a prefix of the other, but only if the prefix is ≥5 chars
           (handles "Sindbaek" vs "Sindbæk" after normalization, but not "Lee" vs "Leech")
        """
        year4 = year[:4]
        for ck, entry in self.bibliography.items():
            ex_year = entry.get("year", "")
            if ex_year != year4:
                continue
            ex_authors = entry.get("author", [])
            if not ex_authors:
                continue
            ex_norm = _norm_author(ex_authors[0].get("family", ""))
            if not ex_norm:
                continue
            if author_norm == ex_norm:
                return ck
            # Prefix match only if the shared prefix is meaningful (≥5 chars)
            min_len = min(len(author_norm), len(ex_norm))
            if min_len >= 5 and author_norm[:min_len] == ex_norm[:min_len]:
                return ck
        return None

    def _new_citekey(self, authors, year, editors=None) -> str:
        """generate_citekey, skipping keys already in the bibliography (seed
        bibliography citekeys are not in the registry)."""
        while True:
            ck = generate_citekey(authors, year, editors=editors)
            if ck not in self.bibliography:
                return ck

    def _candidates_by_author_year(self, author_norm: str, year: str) -> list[str]:
        """
        Every live entry whose first author and year match (same rules as
        _find_by_author_year), in citekey order. Several candidates mean the
        author published more than one work that year, and the citation alone
        cannot say which.
        """
        year4 = year[:4]
        out = []
        for ck in sorted(self.bibliography):
            entry = self.bibliography[ck]
            if entry.get("_deleted") or entry.get("year", "") != year4 or entry.get("generation") == "P":
                continue
            ex_authors = entry.get("author", [])
            ex_norm = _norm_author(ex_authors[0].get("family", "")) if ex_authors else ""
            if not ex_norm:
                continue
            if author_norm == ex_norm:
                out.append(ck)
                continue
            min_len = min(len(author_norm), len(ex_norm))
            if min_len >= 5 and author_norm[:min_len] == ex_norm[:min_len]:
                out.append(ck)
        # several stubs or near-copies of one work are one candidate when a
        # titled entry exists: prefer entries with a title
        titled = [ck for ck in out if (self.bibliography[ck].get("title") or "").strip()]
        return titled or out

    def _match_to_existing(self, header: dict, pdf_name: str) -> str | None:
        """Match an F1 paper to its bibliography entry.

        When the --link-pdfs stage has run, its content-based link decides
        (output/pdf_links.csv); filenames and headers are not used.
        """
        if self.pdf_links is not None:
            ck = self.pdf_links.get(pdf_name)
            return ck if ck in self.bibliography else None
        # Tier 0: Zotero CSV — verify match against header author+year
        if self.zotero_map:
            from .zotero_csv import match_pdf_to_bibliography
            m = match_pdf_to_bibliography(pdf_name, self.zotero_map, self.bibliography)
            if m and m in self.bibliography:
                matched_entry = self.bibliography[m]
                h_authors_check = header.get("author", [])
                h_year_check = _extract_year(header.get("date", ""))
                m_authors = matched_entry.get("author", [])
                m_year = matched_entry.get("year", "")
                # Accept if author+year match, or if no header author/year to check
                if not h_authors_check or not h_year_check:
                    return m
                h_fam_check = _norm_author(h_authors_check[0].get("family", ""))
                m_fam = _norm_author(m_authors[0].get("family", "")) if m_authors else ""
                if h_fam_check and m_fam and h_fam_check == m_fam and h_year_check == m_year:
                    return m
                # Zotero match failed author+year verification — fall through

        h_doi = (header.get("doi") or "").strip().lower()
        h_title = _norm_title(header.get("title", ""))
        h_authors = header.get("author", [])
        h_year = _extract_year(header.get("date", ""))

        for ck, entry in self.bibliography.items():
            if entry.get("generation") == "P":
                continue
            if entry.get("_deleted"):
                continue

            # DOI
            e_doi = (entry.get("doi") or "").strip().lower()
            if h_doi and e_doi and h_doi == e_doi:
                return ck

            # Exact title
            e_title = _norm_title(entry.get("title", ""))
            if h_title and e_title and h_title == e_title and len(h_title) >= 20:
                return ck

            # Author + year
            e_authors = entry.get("author", [])
            e_year = entry.get("year", "")
            if h_year and e_year and h_year == e_year and h_authors and e_authors:
                h_fam = _norm_author(h_authors[0].get("family", ""))
                e_fam = _norm_author(e_authors[0].get("family", ""))
                if h_fam and e_fam and h_fam == e_fam:
                    return ck

        return None

    def _merge_into(self, existing_ck: str, new_ref: dict) -> None:
        """Merge metadata from new_ref into the existing entry."""
        existing = self.bibliography[existing_ck]
        # An F1 entry from the seed bibliography file keeps its title and
        # authors: they come from references.csv, and a longer title from a
        # citing paper's copy is not a better one.
        fixed = existing.get("_resolution_method") == "seed_bibliography" or existing.get("generation") == "P"

        # Merge scalar fields: prefer longer/more complete
        for field in ["title", "journaltitle", "booktitle", "publisher",
                       "location", "doi", "volume", "number", "pages", "series"]:
            if fixed and field == "title":
                continue
            new_val = new_ref.get(field, "")
            old_val = existing.get(field, "")
            if new_val and (not old_val or len(str(new_val)) > len(str(old_val))):
                existing[field] = new_val

        # Merge authors: prefer longer list
        if not fixed and len(new_ref.get("author", [])) > len(existing.get("author", [])):
            existing["author"] = new_ref["author"]

        # Merge cited_by, with the citation texts
        for cb in new_ref.get("cited_by", []):
            self._add_cited_by(existing_ck, cb)
        for cb, recs in (new_ref.get("_citations") or {}).items():
            for r in recs:
                _add_citation_text(existing, cb, r["method"], r["text"], r.get("page"))

        # Keep lowest generation
        gen_order = {"P": 0, "F1": 1, "F2": 2, "F3": 3}
        new_gen = new_ref.get("generation", "")
        old_gen = existing.get("generation", "")
        if gen_order.get(new_gen, 99) < gen_order.get(old_gen, 99):
            existing["generation"] = new_gen

    def _add_cited_by(self, citekey: str, citing_key: str) -> None:
        """Add citing_key to the cited_by list of citekey."""
        if citekey not in self.bibliography:
            return
        entry = self.bibliography[citekey]
        entry.setdefault("cited_by", [])
        if citing_key and citing_key not in entry["cited_by"]:
            entry["cited_by"].append(citing_key)

    # =========================================================================
    # Accessors
    # =========================================================================

    def get_bibliography(self) -> dict[str, dict]:
        return self.bibliography

    def get_processed_papers(self) -> dict[str, dict]:
        return self.processed_papers

    def get_grobid_map(self) -> dict[tuple[str, str], str]:
        return self.grobid_map


# =============================================================================
# Module-level helpers
# =============================================================================

def _squash(t: str) -> str:
    """Letters and digits only, lower case, accents removed: "spa ¨nnbucklor",
    "spännbucklor" and "spänn bucklor" all become "spannbucklor"."""
    import unicodedata
    t = unicodedata.normalize("NFKD", (t or "").lower())
    return "".join(c for c in t if c.isalnum() and not unicodedata.combining(c))


def _title_numbers(t: str) -> set[str]:
    """Numbers in a title, Roman numerals of two letters or more included
    (Part III, Band VIII)."""
    return set(re.findall(r"\d+", t or "")) | {m.lower() for m in re.findall(r"\b[IVXLC]{2,}\b", t or "")}


def find_duplicate_sets(bibliography: dict[str, dict]) -> list[list[str]]:
    """
    Sets of entries that are one work stored more than once. Two entries are
    the same work when they share first author and year and their titles
    agree once squashed (_squash): the shorter title matches the start of
    the longer one at 90% or more, so split words, separated accents, OCR
    damage and text run on from the next reference do not keep them apart.
    Never merged: two F1 entries (separate rows of references.csv), a title
    under four letters, and titles whose numbers differ (Part III, Part VIII).
    """
    from collections import defaultdict
    from rapidfuzz import fuzz
    groups = defaultdict(list)
    for k, e in bibliography.items():
        au = (e.get("author") or [{}])[0]
        fam = _norm_author(au.get("family", "")) if isinstance(au, dict) else ""
        y = _extract_year(str(e.get("date") or e.get("year") or ""))
        if fam and y and len(_squash(e.get("title"))) >= 4:
            groups[(fam, y)].append(k)
    parent: dict[str, str] = {}

    def find(x):
        while parent.get(x, x) != x:
            x = parent[x]
        return x

    def f1(k):
        e = bibliography[k]
        return e.get("_resolution_method") == "seed_bibliography" or e.get("generation") in ("P", "F1")

    for ks in groups.values():
        pairs = []
        for i in range(len(ks)):
            for j in range(i + 1, len(ks)):
                a, b = ks[i], ks[j]
                if f1(a) and f1(b):
                    continue
                ta, tb = bibliography[a].get("title") or "", bibliography[b].get("title") or ""
                na, nb = _title_numbers(ta[:90]), _title_numbers(tb[:90])
                if na and nb and not (na <= nb or nb <= na):
                    continue
                s, l = sorted((_squash(ta), _squash(tb)), key=len)
                if len(s) < 12:
                    same = s == l
                else:
                    n = min(len(s), 60)
                    same = fuzz.ratio(s[:n], l[:n]) >= 90
                if same:
                    pairs.append((a, b))
        # an entry that matches two F1 entries could be either: leave it alone
        n_f1 = defaultdict(int)
        for a, b in pairs:
            if f1(a):
                n_f1[b] += 1
            if f1(b):
                n_f1[a] += 1
        for a, b in pairs:
            if n_f1[a] > 1 or n_f1[b] > 1:
                continue
            ra, rb = find(a), find(b)
            # a set may hold at most one F1 entry
            if ra != rb and not (any(f1(k) for k in ks if find(k) == ra)
                                 and any(f1(k) for k in ks if find(k) == rb)):
                parent[rb] = ra
    sets = defaultdict(list)
    for k in parent:
        sets[find(k)].append(k)
    for root in list(sets):
        if root not in sets[root]:
            sets[root].append(root)
    return [sorted(v) for v in sets.values() if len(v) > 1]


def _reference_text(ref: dict) -> str:
    """
    The text a citing paper used for a reference: GROBID's raw reference
    string or the footnote text when there is one, otherwise the reference
    as the LLM read it, written out from its fields.
    """
    raw = (ref.get("_raw_citation") or ref.get("_source_footnote") or "").strip()
    if raw:
        return raw
    names = "; ".join(f"{a.get('family', '')}, {a.get('given', '')}".strip(", ")
                      for a in (ref.get("author") or []) if isinstance(a, dict))
    parts = [names, f"({_extract_year(ref.get('date', '') or ref.get('year', ''))})",
             ref.get("title", ""), ref.get("journaltitle") or ref.get("booktitle") or "",
             ref.get("pages", "")]
    return ". ".join(p for p in parts if p)


def _add_citation_text(entry: dict, citer: str, method: str, text: str, page=None) -> None:
    """Record, on the cited work, the text citer used and how it was found."""
    recs = entry.setdefault("_citations", {}).setdefault(citer, [])
    text = (text or "").strip()[:600]
    for r in recs:
        if r["text"] == text and r["method"] == method:
            return
    rec = {"method": method, "text": text}
    if page:
        rec["page"] = page
    recs.append(rec)


_ZOTERO_TYPES = {
    "journalArticle": "article", "bookSection": "incollection", "book": "book",
    "thesis": "thesis", "report": "report", "conferencePaper": "inproceedings",
}


def _seed_row_to_entry(row: dict, seed_citekey: str | None, seed_pdf: str) -> dict:
    """One row of the seed bibliography file as an F1 bibliography entry."""
    etype = _ZOTERO_TYPES.get(row.get("entry_type", ""), row.get("entry_type") or "misc")
    entry = {
        "citekey": row["citekey"],
        "entry_type": etype,
        "title": row.get("title", ""),
        "author": row.get("author", []),
        "date": row.get("date", ""),
        "year": row.get("year", ""),
        "doi": row.get("doi", ""),
        "pages": row.get("pages", ""),
        "generation": "F1",
        "cited_by": [seed_citekey] if seed_citekey else [],
        "_source_pdf": seed_pdf,
        "_resolution_method": "seed_bibliography",
    }
    venue = row.get("venue", "")
    if venue:
        entry["journaltitle" if etype == "article" else "booktitle"] = venue
    return normalize_entry(entry)


def _extract_year(date_str: str) -> str:
    """Delegates to utils.extract_year."""
    return extract_year(date_str)


def _norm_title(title: str) -> str:
    if not title:
        return ""
    t = title.lower()
    t = re.sub(r"[^\w\s]", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _norm_author(name: str) -> str:
    """Delegates to utils.norm_author."""
    return norm_author(name) if name else ""


def _token_overlap(a: str, b: str) -> float:
    stops = {"the", "and", "for", "with", "from", "that", "this", "are", "was", "not", "but"}
    ta = {w for w in a.split() if len(w) >= 3 and w not in stops}
    tb = {w for w in b.split() if len(w) >= 3 and w not in stops}
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / min(len(ta), len(tb))