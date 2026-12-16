"""
bibvik.pagetext — Text of each PDF page, with OCR where the text layer fails.

The page text feeds Method 7 (LLM page scan) in detector.py, and the PDF
linking in linker.py. It is read with PyMuPDF from the whole page, ignoring
the crop box (publishers' crop boxes cut off running heads and footnotes).

Every page is checked on its own. A page fails when:
  - it has no text but carries images or drawings (a scan, or text set as
    outlines);
  - private-use characters make up more than 5% of its text (a font with no
    Unicode mapping), or more than three digits come through as private-use
    old-style figures (U+F730 to U+F739);
  - fewer than 1.5% of its words are common function words in the corpus
    languages, more than 16% of its words have a capital inside them, or
    more than 2.5% are broken by a symbol (garbled text, including pages
    printed upside down or sideways).
A paper fails as a whole when years lose their digits (three or more
"th century", "( )" or "(, )" traces with no digit), a font that drops digits.

A failing page is OCR'd on its own, at each rotation in turn when the first
result still fails, and the rotation with the best text is kept. A paper that
fails as a whole, or has more than 30% failing pages, is OCR'd whole, and the
OCR'd copy is also what GROBID reads. OCR always writes copies into
output/ocr/; the PDFs in the input folder are never changed.

Results are cached in output/pages/<pdf stem>.json with each page's checks, so
a rerun reads the same text.
"""

import json
import logging
import re
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

_PRIVATE = re.compile("[\ue000-\uf8ff]")
_OLDSTYLE_DIGITS = re.compile("[\uf730-\uf739]")
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
_WORD3 = re.compile(r"[^\W\d_]{3,}", re.UNICODE)
_MIXED_CASE = re.compile(r"[a-zà-ÿ][A-ZÀ-Þ]")
_SYMBOL_IN_WORD = re.compile(r"[^\W\d_][|\\´µ²{}\[\]<>@#%&*_^~`][^\W\d_]")
_FUNCTION_WORDS = set("""
the and of in to a for on with by from at as is was are or that this which
og i på af til med for den det de en et som er var ikke
och i på av till med för den det de en ett som är var inte
und der die das des den dem ein eine zu im von mit für auf ist sind nicht
et le la les des du de en un une est sont pour dans sur par
w z na się do nie jest o że jak oraz
и в на с по к из о что не для от а это как
""".split())
_MISSING_DIGIT = re.compile(r"(?<![\w\d])(?:st|nd|rd|th)\s+centur|\(\s*\)|\(\s*,\s*\)", re.I)
_YEAR = re.compile(r"\b(1[5-9]|20)\d\d\b")


def _garble(text: str) -> tuple[float, float]:
    """Share of words with a capital inside them, and of words broken by a symbol."""
    w3 = _WORD3.findall(text)
    mixed = sum(bool(_MIXED_CASE.search(w)) for w in w3) / max(len(w3), 1)
    symbol = len(_SYMBOL_IN_WORD.findall(text)) / max(len(_WORD.findall(text)), 1)
    return mixed, symbol


def _page_checks(text: str, has_graphics: bool) -> dict:
    words = _WORD.findall(text.lower())
    n = len(text.strip())
    mixed, symbol = _garble(text)
    checks = {
        "chars": n,
        "years": len(_YEAR.findall(text)),
        "private_use": round(len(_PRIVATE.findall(text)) / max(n, 1), 4),
        "oldstyle_digits": len(_OLDSTYLE_DIGITS.findall(text)),
        "function_words": round(sum(w in _FUNCTION_WORDS for w in words) / max(len(words), 1), 4),
        "mixed_case_words": round(mixed, 4),
        "symbol_broken_words": round(symbol, 4),
    }
    checks["fails"] = (
        (n < 50 and has_graphics)
        or checks["private_use"] > 0.05
        or checks["oldstyle_digits"] > 3
        or (len(words) >= 80 and checks["function_words"] < 0.015)
        or (len(words) >= 80 and (mixed > 0.16 or symbol > 0.025))
    )
    return checks


def _quality(text: str) -> float:
    """Score for choosing between OCR results: function words plus years."""
    words = _WORD.findall(text.lower())
    fw = sum(w in _FUNCTION_WORDS for w in words) / max(len(words), 1)
    mixed, symbol = _garble(text)
    return (fw * 100 + len(_YEAR.findall(text)) - 100 * len(_PRIVATE.findall(text)) / max(len(text), 1)
            - 100 * mixed - 200 * symbol)


def _read_pages(pdf_path: Path) -> list[tuple[str, bool]]:
    import pymupdf
    out = []
    with pymupdf.open(pdf_path) as doc:
        for page in doc:
            text = page.get_text(clip=pymupdf.INFINITE_RECT())
            graphics = bool(page.get_images()) or bool(page.get_drawings())
            out.append((text, graphics))
    return out


# OCR languages in use; narrowed to the installed ones after the first failure
_LANGS: str | None = None


def run_ocr(in_pdf: Path, out_pdf: Path, ocr_config: dict) -> bool:
    """
    OCR in_pdf into out_pdf with ocrmypdf --force-ocr, either installed
    locally or through the command in ocr.command, where {dir} stands for the
    folder holding both files, {uid} and {gid} for the user, and the files are
    passed as /w/<name> (for example
    "docker run --rm --user {uid}:{gid} -v {dir}:/w jbarlow83/ocrmypdf").
    """
    import os
    global _LANGS
    if _LANGS is None:
        _LANGS = ocr_config.get("languages", "eng")
    template = ocr_config.get("command", "")
    if template and in_pdf.parent != out_pdf.parent:
        raise ValueError("run_ocr: input and output must share a folder")
    if not template and not shutil.which("ocrmypdf"):
        logger.error("ocrmypdf not found and ocr.command not set; cannot OCR %s", in_pdf.name)
        return False

    def _cmd(langs):
        args = ["--force-ocr", "--output-type", "pdf", "--optimize", "0", "-q", "-l", langs]
        if template:
            return (shlex.split(template.format(dir=str(in_pdf.parent), uid=os.getuid(), gid=os.getgid()))
                    + args + [f"/w/{in_pdf.name}", f"/w/{out_pdf.name}"])
        return ["ocrmypdf"] + args + [str(in_pdf), str(out_pdf)]

    while True:
        try:
            r = subprocess.run(_cmd(_LANGS), capture_output=True, text=True,
                               timeout=ocr_config.get("timeout", 1800))
        except (subprocess.TimeoutExpired, FileNotFoundError) as e:
            logger.error("OCR failed for %s: %s", in_pdf.name, e)
            return False
        # exit 3: a requested language is not installed. Try each language
        # on its own once and keep the ones that run.
        if r.returncode == 3 and "language" in (r.stdout + r.stderr).lower() and "+" in _LANGS:
            keep = []
            for lang in _LANGS.split("+"):
                t = subprocess.run(_cmd(lang), capture_output=True, text=True,
                                   timeout=ocr_config.get("timeout", 1800))
                if t.returncode != 3:
                    keep.append(lang)
            out_pdf.unlink(missing_ok=True)
            missing = [l for l in _LANGS.split("+") if l not in keep]
            logger.warning("OCR languages not installed: %s; using %s. Install the Tesseract "
                           "language packs (or use an image that has them) to OCR with all of them.",
                           "+".join(missing), "+".join(keep) or "eng")
            _LANGS = "+".join(keep) or "eng"
            continue
        break
    if r.returncode not in (0, 6) or not out_pdf.exists():
        logger.error("OCR failed for %s (exit %d): %s", in_pdf.name, r.returncode, (r.stderr or "")[-300:])
        return False
    return True


def _ocr_page(pdf_path: Path, index: int, rotation: int, ocr_config: dict) -> str | None:
    """OCR text of one page at a rotation, or None when OCR failed."""
    import pymupdf
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        src, dst = tmp / "page.pdf", tmp / "page_ocr.pdf"
        with pymupdf.open(pdf_path) as doc:
            one = pymupdf.open()
            one.insert_pdf(doc, from_page=index, to_page=index)
            one[0].set_rotation((one[0].rotation + rotation) % 360)
            one.save(src)
        if not run_ocr(src, dst, ocr_config):
            return None
        with pymupdf.open(dst) as d:
            return d[0].get_text(clip=pymupdf.INFINITE_RECT())


def page_texts(pdf_path: str | Path, output_dir: str | Path, ocr_config: dict | None = None) -> dict:
    """
    Return {"pages": [text, ...], "checks": [...], "ocr_pdf": path or None,
    "pages_ocr": [page numbers], "source": pdf name}, cached per PDF.
    """
    pdf_path = Path(pdf_path)
    output_dir = Path(output_dir)
    ocr_config = ocr_config or {}
    cache = output_dir / "pages" / f"{pdf_path.stem}.json"
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))

    pages = _read_pages(pdf_path)
    checks = [_page_checks(t, g) for t, g in pages]
    texts = [t for t, _ in pages]
    whole = "\n".join(texts)
    missing_digits = len(_MISSING_DIGIT.findall(whole))
    n_fail = sum(c["fails"] for c in checks)
    result = {"source": pdf_path.name, "pages": texts, "checks": checks, "ocr_pdf": None,
              "pages_ocr": [], "missing_digit_traces": missing_digits}
    ocr_failed = False

    if ocr_config.get("enabled", True) and (missing_digits >= 3 or n_fail > 0.3 * max(len(pages), 1)):
        # OCR the whole paper into a copy; GROBID reads this copy too
        ocr_dir = output_dir / "ocr"
        ocr_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ocr_dir) as tmp:
            tmp = Path(tmp)
            shutil.copy2(pdf_path, tmp / "in.pdf")
            ok = run_ocr(tmp / "in.pdf", tmp / "out.pdf", ocr_config)
            ocr_failed |= not ok
            if ok:
                ocr_pdf = ocr_dir / pdf_path.name
                shutil.move(str(tmp / "out.pdf"), str(ocr_pdf))
                new = _read_pages(ocr_pdf)
                if len(new) == len(texts):
                    for i, (t, g) in enumerate(new):
                        if _quality(t) > _quality(texts[i]):
                            texts[i] = t
                            result["pages_ocr"].append(i + 1)
                    result["ocr_pdf"] = str(ocr_pdf)
        checks = [_page_checks(t, pages[i][1]) for i, t in enumerate(texts)]

    if ocr_config.get("enabled", True):
        # pages still failing: OCR each on its own, trying each rotation. In
        # a document of 60 pages or more (a book) that mostly reads fine, a
        # page failing only for having no text and an image is a plate or a
        # figure, and is left alone: OCR finds nothing there to read.
        book = len(texts) >= 60
        for i, c in enumerate(checks):
            if not c["fails"]:
                continue
            only_image = c["chars"] < 50 and not (
                c["private_use"] > 0.05 or c["oldstyle_digits"] > 3)
            if book and only_image:
                continue
            best, best_rot = texts[i], None
            for rot in (0, 180, 90, 270):
                t = _ocr_page(pdf_path, i, rot, ocr_config)
                if t is None:
                    ocr_failed = True
                    break
                if _quality(t) > _quality(best):
                    best, best_rot = t, rot
                if t and not _page_checks(t, True)["fails"]:
                    break
            if best_rot is not None:
                texts[i] = best
                result["pages_ocr"].append(i + 1)
                result.setdefault("rotations", {})[str(i + 1)] = best_rot
        checks = [_page_checks(t, pages[i][1]) for i, t in enumerate(texts)]

    result["pages"] = texts
    result["checks"] = checks
    result["pages_ocr"] = sorted(set(result["pages_ocr"]))
    if result["pages_ocr"]:
        logger.info("%s: OCR text used on pages %s", pdf_path.name, result["pages_ocr"])
    # a reading with a failed OCR run is not cached, so the next run retries it
    if not ocr_failed:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return result
