# Citation Detection Method

> **Note:** This document was drafted with the assistance of Claude (Anthropic,
> claude-sonnet-4-6, May 2026) and reviewed by the project author. All cited
> sources were independently verified to exist before inclusion. No sources have
> been inferred or hallucinated.

## Purpose

For each paper in the corpus, BibVik applies seven citation detection methods
independently and merges their results. This document describes the design
rationale, each method, the merging logic, and known limitations.

## Design rationale: no single authoritative source

The conventional approach to citation extraction treats the bibliography
section as ground truth and links inline citations to it. This works well for
standardised journal articles but fails systematically for the BibVik corpus,
which includes:

- Footnote-style papers (Chicago style) where the bibliography is embedded in
  footnotes rather than a separate section
- Papers with non-standard or absent bibliography sections
- Papers where the bibliography appears in the body text rather than a
  dedicated reference section (e.g. under a "Litteratur" heading)
- Discursive citations not recognisable as formal (author, year) pairs
- Non-English citation styles (Scandinavian, German, French)
- Scanned PDFs where OCR quality affects text layer reliability
- PDFs with font encoding failures where text extraction produces
  private-use Unicode characters rather than readable text
- Bibliography entries that span PDF page breaks, causing GROBID's structured
  parser to produce fragmented garbage entries

The seven-method approach reflects a design principle: no single source is
treated as authoritative. Each method has different strengths and failure modes.
Running all seven and merging their results produces a more complete record than
any single method alone. The tradeoff is speed — Method 4 (LLM body scan) is
the bottleneck — but completeness is the priority for this research.

This approach is consistent with the evaluation methodology in:

> Tkaczyk, D., Collins, A., Sheridan, P., & Beel, J. (2018). Machine Learning
> vs. Rules and Out-of-the-Box vs. Retrained: An Evaluation of Open-Source
> Bibliographic Reference and Citation Parsers. In *Proceedings of the 18th
> ACM/IEEE Joint Conference on Digital Libraries (JCDL '18)*, Fort Worth, TX,
> pp. 99–108. DOI: 10.1145/3197026.3197048.

That paper evaluates ten reference parsing tools including GROBID and finds
that no single tool dominates across all document types and citation styles,
motivating ensemble approaches.

## The seven methods

### Method 1: GROBID bibliography extraction

GROBID (GeneRation Of BIbliographic Data) applies Conditional Random Field
models to parse the PDF's reference list into structured `<biblStruct>` entries
in TEI-XML format. Each entry contains author names, title, journal, book,
volume, pages, DOI, and other metadata as available.

**Implemented in:** `tei_parser.py` (`parse_tei_references()`), called from
`detector.py` (`_method_grobid_bibliography()`).

**Filtering:** Before GROBID-derived entries are added to the bibliography,
each is checked by `_is_reconstructible()` in `graph.py`. This function asks
whether the parsed fields are sufficient to assemble a minimal Chicago
author-date citation for the entry's type. Entries that fail — missing author,
year, or title in a way no legitimate citation style would produce — are skipped
when an LLM is configured. Method 6 recovers any legitimate references lost to
GROBID parsing failures. When no LLM is configured, all GROBID entries are kept
as the best available data. See *GROBID entry filtering* below.

**Post-processing:** GROBID frequently collapses multiple references by the same
author into a single entry when the reference list uses the humanities dash
convention (e.g. `—1987. Title Two.` where the dash replaces the repeated
author name). A compound reference splitter in `tei_parser.py` detects these
patterns and splits them into individual entries, preserving the original
author. It also detects cases where GROBID merged references from different
authors (an author-boundary merge).

**Output:** (author, year) pairs for deduplication, plus full structured
metadata for graph building.

**Strengths:** Richest structured metadata. DOIs when available. Handles
complex bibliography layouts better than regex.

**Weaknesses:** Trained predominantly on STEM journal articles. Under-performs
on humanities citation conventions, non-standard layouts, footnote-only papers.
Misses citations that appear only in the body text. Fails on bibliography
entries that span PDF page breaks.

### Method 2: GROBID inline marker extraction

GROBID annotates inline citations in the body text as `<ref type="bibr">`
elements, linking them to their corresponding bibliography entries via `target`
attributes. We extract (author, year) pairs from the marker text of these
elements independently of whether the corresponding bibliography entry was
successfully parsed.

**Implemented in:** `detector.py` (`_method_grobid_inline()`).

**Rationale:** GROBID may successfully identify an inline citation marker even
when its bibliography entry was malformed or missing. Extracting from markers
provides a second route to detecting the citation even when Method 1 fails for
that entry.

**Strengths:** ML-detected, handles diverse inline citation styles.

**Weaknesses:** Only catches citations that GROBID recognised as references.
Does not detect citations GROBID missed entirely.

### Method 3: Regex pattern matching

Regular expression patterns applied to the raw body text, independent of GROBID.
Two pattern families are used:

- **Parenthetical:** `(Smith 2020)`, `(Smith and Jones 2020)`, `(Smith et al. 2020)`,
  semicolon-separated groups `(Smith 2020; Jones 2021)`
- **Narrative:** `Smith (2020)`, `Smith and Jones (2020)`

Patterns handle non-English name particles (`de`, `van`, `von`, `di`) and
connectors (`og`, `und`, `och`, `et` for and). Non-ASCII characters in author
names (Scandinavian, German, French) are matched via Unicode character ranges.

**Implemented in:** `detector.py` (module-level compiled regexes, `_method_regex()`).

**Compatibility:** Python 3.14 introduced stricter regex parsing. The patterns
are compiled with a try/except fallback to simplified patterns if the primary
patterns cause `re.PatternError`. En-dash and em-dash characters are expressed
as `\u2013\u2014` Unicode escapes rather than literal characters.

**Strengths:** Fast. Catches formally styled author-year citations that GROBID
missed. Provides citation contexts (surrounding text) for unmatched citations.

**Weaknesses:** Cannot detect discursive references, citations with
organisational authors, or numbered citation styles. Prone to false positives
on non-citation text that matches the pattern. Least reliable method for
multilingual text.

### Method 4: LLM body scan

Each paragraph is sent to the local LLM (qwen3.5:35b via Ollama) with a prompt
asking it to identify all referenced works. The LLM returns a JSON array of
`{first_author, year}` pairs.

**Implemented in:** `detector.py` (`_method_llm_body()`), prompt defined as
`_LLM_BODY_DETECT`.

**Prompts as published methodology:** The prompt is defined as a readable string
constant in source code (`_LLM_BODY_DETECT` in `detector.py`) so it can be
inspected, quoted, and critiqued in the methods section of publications.

**Caching:** Paragraph text is hashed (MD5) and results are cached in memory.
On subsequent runs against the same paragraph, the cached result is used
without re-querying the LLM. Only non-empty results are cached — failed queries
are retried on the next run.

**Batching:** The `detection_batch_size` config parameter controls how many
paragraphs are processed per LLM call. Currently set to 1 (one paragraph per
call) after an earlier attempt at true batching (multiple paragraphs per call)
broke response parsing. Revisiting this is item E on the project todo.

**Strengths:** Most comprehensive. Catches discursive references, organisational
authors, and any citation style recognisable to the LLM.

**Weaknesses:** Slowest method by a large margin. May produce false positives.
Requires Ollama to be running; skipped if unavailable.

### Method 5: LLM footnote extraction

Each footnote containing a year pattern is sent to the LLM with a structured
extraction prompt. Unlike Method 4 (which returns only author+year), Method 5
requests full structured bibliographic metadata: title, journal, volume, pages,
entry type, co-authors. The LLM returns a JSON array where each element
represents one distinct work cited in the footnote.

**Implemented in:** `detector.py` (`_method_llm_footnotes()`), prompt defined
as `_LLM_FOOTNOTE_EXTRACT`. Footnotes are extracted from TEI-XML by
`parse_tei_footnotes()` in `tei_parser.py`.

**Rationale:** Corpus-wide scanning found footnote-embedded bibliographic
references in 22 footnotes across 10 papers. Papers using Chicago footnote style
embed full references in footnotes rather than a separate bibliography section;
GROBID's standard bibliography extractor misses these entirely. Method 5 is
essential for these papers.

**Rich entries:** Method 5 produces "rich entries" — structured bibliography
records with full metadata — rather than just (author, year) pairs. These are
passed directly to the graph builder for incorporation into the bibliography.

**Strengths:** Extracts rich metadata from footnote prose. Handles multiple
references per footnote (a single footnote may cite several works).

**Weaknesses:** Depends on LLM accuracy. Short footnotes and those without year
patterns are filtered out before sending to the LLM.

### Method 6: LLM bibliography re-parse from raw text

GROBID writes a `<div type="references">` element in the TEI `<back>` section
containing the original reference list as continuous raw text. This text is what
GROBID parsed into `<biblStruct>` elements, but two classes of GROBID failure
leave the raw text intact while producing bad structured output:

- **Page-break fragments:** A bibliography entry that spans a PDF page break
  is split into two `<biblStruct>` elements — one ending mid-sentence, one
  beginning mid-sentence. The raw div text contains the complete entry.
- **Pre-split dash-abbreviated series:** Some reference lists use dashes to
  abbreviate repeated author names (`—1987. Title Two.`). GROBID sometimes
  creates a separate `<biblStruct>` for each dash-abbreviated entry, losing
  the author context in subsequent entries. The raw div text preserves the
  connection.

Method 6 sends the raw reference text to the LLM in pieces of about 3,500
characters (`llm.detection_piece_chars`), split between references (GROBID's
raw reference strings when available, otherwise lines), and requests structured
entries in the same format as Method 5. A piece that fails (no answer, or an
answer that is not valid JSON) is split at its middle line and both halves are
retried, twice at most. For entries GROBID
parsed correctly, deduplication catches the duplicates; for GROBID failures,
the LLM version fills the gap.

**Implemented in:** `tei_parser.py` (`get_raw_references_text()`), `detector.py`
(`_method_llm_bib_reparse()`, prompt `_LLM_BIB_REPARSE`).

**Scope:** 360 of 380 F1 papers have a populated references div. 20 papers have
an empty references div — these are logged as warnings and Method 6 falls back
to the body text tail (see below).

**Body-text fallback:** When the references div is empty, Method 6 sends the
last 3,000 characters of the body text to the LLM instead. Some papers in the
corpus place their bibliography at the end of the body text under a non-standard
heading (e.g. "Litteratur") rather than in a dedicated references section.
GROBID does not recognise these as reference sections and leaves the div empty.
The body-tail fallback recovers bibliography entries from these cases.
`_is_reconstructible()` filters any garbage entries the LLM extracts from
non-bibliography body text (figure captions, prose, data tables).

**Token budget:** A single call for a whole list hit the 4,096-token cap on long
lists and lost every reference after the cut. Pieces keep each answer well under
`llm.detection_max_tokens` (default 8,192).

**Rich entries:** Like Method 5, Method 6 produces rich entries with full
metadata that flow through the existing integration path in `graph.py`.
Entries are marked `_resolution_method: "llm_bib_reparse"` for provenance.

**Blank-title fallback:** When the LLM extracts a valid author+year for an
entry but returns an empty title — plausibly caused by the single-call
token budget above being exhausted partway through a long reference list,
or a genuinely unparseable page-broken fragment — the entry is no longer
created with nothing to fall back on. `_locate_reference_snippet()` searches
the original raw reference-list text for that author+year and, if found,
stores a bounded window of surrounding text as `_source_footnote` on the
entry, matching the fallback Method 5 already provides. This does not
attempt to recover the title itself; it only ensures the entry isn't a
completely unrecoverable blank ghost. A retrospective audit of the live
bibliography (2026-08-11) found 9 such entries under a single source paper
with `_source_footnote` empty prior to this fix — see `todo.md` for the
full investigation and scope across the corpus.

**Strengths:** Recovers entries that GROBID's structured parser cannot handle
due to page-break fragmentation or dash-abbreviation pre-splitting. Operates on
the same source text GROBID used, bypassing its ML parser entirely.

**Weaknesses:** Several LLM calls per paper. Depends on LLM accuracy for reference list parsing. Skipped when no
LLM is configured or when the references div is empty.

## GROBID entry filtering

Before any GROBID-derived entry is added to the bibliography, `_is_reconstructible()`
in `graph.py` checks whether the normalized fields are sufficient to assemble a
minimal Chicago author-date citation. The check is framed as: can this entry be
identified as a publication?

Requirements by entry type:
- `article`, `incollection`, `inproceedings`, `thesis`: author + year + title
- `book`: (author or editor) + year + title
- `misc`: year + (author or title)

An additional check catches page-break fragments regardless of parsed fields:
a raw citation starting with a lowercase character that is not a known particle
(`von`, `van`, `de`, etc.) is a mid-word continuation and is unconditionally
skipped.

The check runs after `normalize_entry()`, so it operates on cleaned and
type-inferred fields. It is conditional on an LLM being configured — when no
LLM is available, all GROBID entries are kept as the best available data, since
Method 6 will not be running to recover anything.

### Method 7: LLM page scan

Each page's text, from `pagetext.py` (after OCR swaps, see below), is sent to
the LLM with the last lines of the previous page
(`llm.page_scan_context_lines`, default 6), so a reference broken across pages
is read whole. The LLM returns every reference on the page as either full (a
reference-list entry or a footnote's first citation) or short (author, short
title, year, page, as in later footnotes).

Full references are deduplicated across pages and become rich entries marked
`_resolution_method: "llm_page_scan"`. Each short reference is matched to a
full one: surname equal, or one letter apart for names of five or more letters,
and 80% of the short title's words in the full title; with no title, the year;
with neither, the surname alone. Short references with no full match go only
to the author-year path, never into the bibliography as entries.

**Implemented in:** `detector.py` (`_method_llm_page_scan()`, prompt
`_LLM_PAGE_SCAN`).

**Strengths:** Independent of GROBID's segmentation of the paper: reads
footnote-style papers, reference lists GROBID did not label, and lists
interleaved with page headers or two-column layouts.

**Weaknesses:** One LLM call per page; the slowest method.

## Coverage

`detect_all_citations()` returns a `completeness` record per paper:

- `intext_citations`, `intext_coverage`, `intext_not_found`: the in-text
  author-year citations found by Methods 2–4, the share of them that an entry
  from Methods 1, 5, 6 or 7 accounts for, and those not accounted for.
- `page_scan`: Method 7's counts (pages, failed pages, full, short, short
  matched, short only) and `short_coverage`, the share of short references
  matched to a full one.

Low in-text coverage points to a missed or broken reference list; low short
coverage, to missed footnote references. `--audit` reports both per paper.

## LLM settings and cache

All reference-extraction calls (Methods 5, 6 and 7) run at temperature 0
(`llm.detection_temperature`) with a fixed seed (`llm.seed`), and with
thinking disabled. JSON answers are read with control characters allowed,
since PDF text carries them. Every answer is stored in `output/llm_cache/`
under a hash of the model, backend, settings and prompt; a rerun with the same
inputs reads the stored answer and sends no request.

## Merging and deduplication

After all seven methods run, their results are merged by `_merge_all()` in
`detector.py`. The merge key is `(normalised_author, year)` where normalisation
uses `unidecode` transliteration and strips non-alphabetic characters — the same
normalisation used throughout the pipeline for author name handling.

When multiple methods detect the same citation, their method tags are combined
in the `methods` list of the merged record. This provenance is stored in the
graph state and will support later analysis of method coverage and reliability.

Occurrence counts are accumulated across methods; up to five citation contexts
are stored per merged citation (drawn from whichever methods provided them).

## PDF processing failure modes and fallbacks

### Page checks and OCR before GROBID (`pagetext.py`)

Before GROBID, each PDF's text is read page by page with PyMuPDF and cached in
`output/pages/`. A page fails its checks when it has under 50 characters and
carries images, when private-use glyphs exceed 5% of it, when more than three
old-style digit glyphs (U+F730–F739, a font whose digits do not map to text)
appear, or, on pages of 80 words or more, when function words (in English,
Danish, Norwegian, Swedish, German, French, Polish and Russian) fall below
1.5% of the words, mixed-case words exceed 16%, or symbol-broken words exceed
2.5%.

A PDF with three or more missing-digit traces (an empty pair of parentheses
where a year belongs) or more than 30% failing pages is OCRed whole with
`ocrmypdf --force-ocr` into `output/ocr/`, and each page keeps whichever
reading scores better. Pages still failing are OCRed one at a time at
rotations of 0, 180, 90 and 270 degrees, keeping the best reading. GROBID
receives the OCR copy, and Method 7 reads the swapped page text. The original
PDFs are never changed. ocrmypdf runs locally or through the command in
`ocr.command` (for example a Docker image).

GROBID's own failures are caught by the fallbacks in `bibvik/grobid_client.py`:

### Tier 1: ocrmypdf (scanned PDFs, no text layer)

When GROBID returns `[NO_BLOCKS]`, the PDF has no embedded text layer — it is
a scanned image. `ocrmypdf` writes an OCR copy to `output/ocr/` and GROBID
retries with it.

### Tier 2: pdftoppm + Tesseract (structural failures and font encoding)

**`[BAD_INPUT_DATA]` (error code 134):** GROBID's PDF parser crashes before
any text extraction. Example: Paterson et al 2014.

**Font encoding failure:** GROBID extracts text consisting largely of
private-use Unicode characters (U+E000–U+F8FF) because the PDF uses a custom
font with no standard Unicode mapping. Example: Feveile 2012. Detected by
checking whether private-use Unicode exceeds 5% of a sample of the TEI body text.

In both cases, `_run_pdftoppm_tesseract()` renders each page to a 300 DPI PNG
with `pdftoppm`, OCRs with Tesseract (nor+swe+dan+deu+eng+fra+pol+ukr), and
produces a new PDF with a standard text layer. Cached in `output/ocr/`.

### Known unresolvable cases in the F1 corpus

Investigation of the 20 empty-references-div papers:

| Category | Papers | Coverage |
|---|---|---|
| Genuinely sparse intro chapters | Andersson et al 2008, Andrén et al 2006 | 1–2 citations (expected) |
| Well-covered by Methods 2–5 | Aannestad 2018, Cannell 2016, Macphail & Linderholm 2016, Naum 2004, Perry 2019, Roslund 2013, Runge 2018, Myrberg 2009 | 14–93 citations |
| Bibliography in body text | Pentz et al 2009, Tummuscheit 2012 | Method 6 body-tail fallback |
| Journal special section, no embedded bibliography | Vésteinsson & McGovern 2012 (6 chapters) | Methods 2–5 |
| Incomplete PDF | Skre 2011 - The Inhabitants Activities | Methods 2–5 |
| Alternate OCR candidates | Gardeła 2014, Moen 2020, Paterson et al 2014, Feveile 2012 | Tier 2 fallback |

## Known limitations
but also increases the risk of false positives. Method 3 (regex) is the most
prone to false positives; Method 1 (GROBID bibliography) is the most precise.
The merged result is the union of all detections — no method's output is
discarded.

**LLM dependency:** Methods 4, 5, and 6 require Ollama to be running with a
compatible model. If unavailable, the pipeline falls back to Methods 1–3.
For the full corpus run, this means LLM-only detections (discursive references,
footnote-embedded citations, page-break fragment recoveries) will be absent
unless Ollama is available.

**Language:** Regex patterns (Method 3) handle the six corpus languages
explicitly. Methods 1, 2, 4, 5, and 6 are language-agnostic in principle,
though GROBID's models were trained predominantly on English-language literature
and may under-perform on non-English papers.

**Non-unique citekeys across methods:** Different methods may extract the same
citation with different author name forms (e.g. "Sindbæk" vs "Sindbaek").
The normalisation step collapses these, but edge cases (very short surnames,
particle variations) may produce spurious duplicates or missed merges.

**Empty references div:** 20 papers in the F1 corpus have a `<div type="references">`
that is present but empty — GROBID's bibliography extraction failed for those
papers. Method 6 is skipped for these; a warning is logged. Whether those papers
have accessible bibliography sections is a matter for follow-up (todo AE).

## Design rationale: no single authoritative source

The conventional approach to citation extraction treats the bibliography
section as ground truth and links inline citations to it. This works well for
standardised journal articles but fails systematically for the BibVik corpus,
which includes:

- Footnote-style papers (Chicago style) where the bibliography is embedded in
  footnotes rather than a separate section
- Papers with non-standard or absent bibliography sections
- Discursive citations not recognisable as formal (author, year) pairs
- Non-English citation styles (Scandinavian, German, French)
- Scanned PDFs where OCR quality affects text layer reliability

The five-method approach reflects a design principle: no single source is
treated as authoritative. Each method has different strengths and failure modes.
Running all five and merging their results produces a more complete record than
any single method alone. The tradeoff is speed — Method 4 (LLM body scan) is
the bottleneck — but completeness is the priority for this research.

This approach is consistent with the evaluation methodology in:

> Tkaczyk, D., Collins, A., Sheridan, P., & Beel, J. (2018). Machine Learning
> vs. Rules and Out-of-the-Box vs. Retrained: An Evaluation of Open-Source
> Bibliographic Reference and Citation Parsers. In *Proceedings of the 18th
> ACM/IEEE Joint Conference on Digital Libraries (JCDL '18)*, Fort Worth, TX,
> pp. 99–108. DOI: 10.1145/3197026.3197048.

That paper evaluates ten reference parsing tools including GROBID and finds
that no single tool dominates across all document types and citation styles,
motivating ensemble approaches.

## The five methods

### Method 1: GROBID bibliography extraction

GROBID (GeneRation Of BIbliographic Data) applies Conditional Random Field
models to parse the PDF's reference list into structured `<biblStruct>` entries
in TEI-XML format. Each entry contains author names, title, journal, volume,
pages, DOI, and other metadata as available.

**Implemented in:** `tei_parser.py` (`parse_tei_references()`), called from
`detector.py` (`_method_grobid_bibliography()`).

**Post-processing:** GROBID frequently collapses multiple references by the same
author into a single entry when the reference list uses the humanities dash
convention (e.g. `—1987. Title Two.` where the dash replaces the repeated
author name). A compound reference splitter in `tei_parser.py` detects these
patterns and splits them into individual entries, preserving the original
author. It also detects cases where GROBID merged references from different
authors (an author-boundary merge).

**Output:** (author, year) pairs for deduplication, plus full structured
metadata for graph building.

**Strengths:** Richest structured metadata. DOIs when available. Handles
complex bibliography layouts better than regex.

**Weaknesses:** Trained predominantly on STEM journal articles. Under-performs
on humanities citation conventions, non-standard layouts, footnote-only papers.
Misses citations that appear only in the body text.

### Method 2: GROBID inline marker extraction

GROBID annotates inline citations in the body text as `<ref type="bibr">`
elements, linking them to their corresponding bibliography entries via `target`
attributes. We extract (author, year) pairs from the marker text of these
elements independently of whether the corresponding bibliography entry was
successfully parsed.

**Implemented in:** `detector.py` (`_method_grobid_inline()`).

**Rationale:** GROBID may successfully identify an inline citation marker even
when its bibliography entry was malformed or missing. Extracting from markers
provides a second route to detecting the citation even when Method 1 fails for
that entry.

**Strengths:** ML-detected, handles diverse inline citation styles.

**Weaknesses:** Only catches citations that GROBID recognised as references.
Does not detect citations GROBID missed entirely.

### Method 3: Regex pattern matching

Regular expression patterns applied to the raw body text, independent of GROBID.
Two pattern families are used:

- **Parenthetical:** `(Smith 2020)`, `(Smith and Jones 2020)`, `(Smith et al. 2020)`,
  semicolon-separated groups `(Smith 2020; Jones 2021)`
- **Narrative:** `Smith (2020)`, `Smith and Jones (2020)`

Patterns handle non-English name particles (`de`, `van`, `von`, `di`) and
connectors (`og`, `und`, `och`, `et` for and). Non-ASCII characters in author
names (Scandinavian, German, French) are matched via Unicode character ranges.

**Implemented in:** `detector.py` (module-level compiled regexes, `_method_regex()`).

**Compatibility:** Python 3.14 introduced stricter regex parsing. The patterns
are compiled with a try/except fallback to simplified patterns if the primary
patterns cause `re.PatternError`. En-dash and em-dash characters are expressed
as `\u2013\u2014` Unicode escapes rather than literal characters.

**Strengths:** Fast. Catches formally styled author-year citations that GROBID
missed. Provides citation contexts (surrounding text) for unmatched citations.

**Weaknesses:** Cannot detect discursive references, citations with
organisational authors, or numbered citation styles. Prone to false positives
on non-citation text that matches the pattern. Least reliable method for
multilingual text.

### Method 4: LLM body scan

Each paragraph is sent to the local LLM (qwen3.5:35b via Ollama) with a prompt
asking it to identify all referenced works. The LLM returns a JSON array of
`{first_author, year}` pairs.

**Implemented in:** `detector.py` (`_method_llm_body()`), prompt defined as
`_LLM_BODY_DETECT`.

**Prompts as published methodology:** The prompt is defined as a readable string
constant in source code (`_LLM_BODY_DETECT` in `detector.py`) so it can be
inspected, quoted, and critiqued in the methods section of publications.

**Caching:** Paragraph text is hashed (MD5) and results are cached in memory.
On subsequent runs against the same paragraph, the cached result is used
without re-querying the LLM. Only non-empty results are cached — failed queries
are retried on the next run.

**Batching:** The `detection_batch_size` config parameter controls how many
paragraphs are processed per LLM call. Currently set to 1 (one paragraph per
call) after an earlier attempt at true batching (multiple paragraphs per call)
broke response parsing. Revisiting this is item E on the project todo.

**Strengths:** Most comprehensive. Catches discursive references, organisational
authors, and any citation style recognisable to the LLM.

**Weaknesses:** Slowest method by a large margin. May produce false positives.
Requires Ollama to be running; skipped if unavailable.

### Method 5: LLM footnote extraction

Each footnote containing a year pattern is sent to the LLM with a structured
extraction prompt. Unlike Method 4 (which returns only author+year), Method 5
requests full structured bibliographic metadata: title, journal, volume, pages,
entry type, co-authors. The LLM returns a JSON array where each element
represents one distinct work cited in the footnote.

**Implemented in:** `detector.py` (`_method_llm_footnotes()`), prompt defined
as `_LLM_FOOTNOTE_EXTRACT`. Footnotes are extracted from TEI-XML by
`parse_tei_footnotes()` in `tei_parser.py`.

**Rationale:** Corpus-wide scanning found footnote-embedded bibliographic
references in 22 footnotes across 10 papers. Papers using Chicago footnote style
embed full references in footnotes rather than a separate bibliography section;
GROBID's standard bibliography extractor misses these entirely. Method 5 is
essential for these papers.

**Rich entries:** Method 5 produces "rich entries" — structured bibliography
records with full metadata — rather than just (author, year) pairs. These are
passed directly to the graph builder for incorporation into the bibliography.

**Strengths:** Extracts rich metadata from footnote prose. Handles multiple
references per footnote (a single footnote may cite several works).

**Weaknesses:** Depends on LLM accuracy. Short footnotes and those without year
patterns are filtered out before sending to the LLM.

## Merging and deduplication

After all five methods run, their results are merged by `_merge_all()` in
`detector.py`. The merge key is `(normalised_author, year)` where normalisation
uses `unidecode` transliteration and strips non-alphabetic characters — the same
normalisation used throughout the pipeline for author name handling.

When multiple methods detect the same citation, their method tags are combined
in the `methods` list of the merged record. This provenance is stored in the
graph state and will support later analysis of method coverage and reliability.

Occurrence counts are accumulated across methods; up to five citation contexts
are stored per merged citation (drawn from whichever methods provided them).

## Known limitations

**Completeness vs. false positives:** Running all five methods increases recall
but also increases the risk of false positives. Method 3 (regex) is the most
prone to false positives; Method 1 (GROBID bibliography) is the most precise.
The merged result is the union of all detections — no method's output is
discarded.

**LLM dependency:** Methods 4 and 5 require Ollama to be running with a
compatible model. If unavailable, the pipeline falls back to Methods 1–3.
For the full corpus run, this means LLM-only detections (discursive references,
footnote-embedded citations) will be absent unless Ollama is available.

**Language:** Regex patterns (Method 3) handle the six corpus languages
explicitly. Methods 1, 2, 4, and 5 are language-agnostic in principle, though
GROBID's models were trained predominantly on English-language literature and
may under-perform on non-English papers.

**Non-unique citekeys across methods:** Different methods may extract the same
citation with different author name forms (e.g. "Sindbæk" vs "Sindbaek").
The normalisation step collapses these, but edge cases (very short surnames,
particle variations) may produce spurious duplicates or missed merges.