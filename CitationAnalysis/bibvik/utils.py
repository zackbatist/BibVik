"""
bibvik.utils — Shared utilities.

Responsibilities:
- Configuration loading and validation
- Citekey generation (lastnameyear with a/b/c disambiguation)
- JSON I/O with UTF-8 guarantees
- Logging setup
- Graceful cancellation (SIGINT handler that writes partial state)
"""

import json
import logging
import re
import signal
import sys
from pathlib import Path
from typing import Any, Callable

import yaml
from unidecode import unidecode


# =============================================================================
# Configuration
# =============================================================================

def load_config(config_path: str = "config.yaml") -> dict:
    """Load and validate the YAML configuration file."""
    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"Configuration file not found: {config_path}")

    with open(path, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    required = ["seed_paper", "f1_pdf_dir"]
    for field in required:
        if field not in config or not config[field]:
            raise ValueError(f"Required config field '{field}' is missing. Edit {config_path}.")

    # Defaults
    config.setdefault("output_dir", "./output")
    config.setdefault("log_level", "INFO")
    config.setdefault("save_tei_xml", True)

    g = config.setdefault("grobid", {})
    g.setdefault("base_url", "http://localhost:8070")
    g.setdefault("timeout", 120)
    g.setdefault("container_name", "grobid-server")

    llm = config.setdefault("llm", {})
    llm.setdefault("base_url", "http://localhost:11434")
    llm.setdefault("backend", "ollama")
    llm.setdefault("model", "qwen3.5:35b")
    llm.setdefault("detection_model", "")
    llm.setdefault("detection_batch_size", 4)
    llm.setdefault("temperature", 0.3)
    llm.setdefault("max_tokens", 2048)
    llm.setdefault("timeout", 300)
    llm.setdefault("extra_urls", [])  # Additional LLM endpoints for multi-GPU
    llm.setdefault("detection_temperature", 0.0)
    llm.setdefault("seed", 42)
    llm.setdefault("detection_max_tokens", 8192)
    llm.setdefault("detection_piece_chars", 3500)
    llm.setdefault("page_scan_context_lines", 6)

    ctx = config.setdefault("context", {})
    ctx.setdefault("sentence_window", 3)
    ctx.setdefault("boundary_threshold", 150)

    cl = config.setdefault("clustering", {})
    cl.setdefault("min_cooccurrence", 2)
    cl.setdefault("run_content_enriched", True)

    return config


# =============================================================================
# Logging
# =============================================================================

# =============================================================================
# Logging
# =============================================================================

def setup_logging(level: str = "INFO", log_file: Path | None = None) -> logging.Logger:
    """
    Configure logging with two handlers:

    - File handler (DEBUG): full detail, timestamps, module names.
      Written to log_file if provided (default: output/bibvik.log).
      This is the complete record for post-run inspection.

    - Stream handler (WARNING+): only warnings and errors to stdout.
      Clean terminal output during runs comes from explicit print() calls,
      not from INFO log messages. This avoids the noisy timestamp+module
      prefix on every line of terminal output.
    """
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)

    # Remove any existing handlers (e.g. from basicConfig calls)
    root.handlers.clear()

    # ── File handler: full detail ─────────────────────────────────────────────
    if log_file is not None:
        log_file = Path(log_file)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)-7s] %(name)s: %(message)s",
            datefmt="%H:%M:%S",
        ))
        root.addHandler(fh)

    # ── Stream handler: warnings and errors only ──────────────────────────────
    # INFO and DEBUG go to the log file only; terminal output is via print().
    sh = logging.StreamHandler(sys.stdout)
    sh.setLevel(logging.WARNING)
    sh.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    root.addHandler(sh)

    return logging.getLogger("bibvik")


# =============================================================================
# Citekey generation
# =============================================================================

_citekey_registry: dict[str, int] = {}


def reset_citekey_registry():
    """Clear citekey disambiguation state."""
    global _citekey_registry
    _citekey_registry = {}


# Title words left out of a citekey: articles, prepositions and conjunctions
# in the corpus languages, and the "re" of "Re-thinking". The same rule gave
# the F1 citekeys in references.csv.
_CITEKEY_STOPWORDS = set("""
a an the of in on at to for from with by and or re
der die das des den dem ein eine einer eines und von zu zum zur im am auf aus mit uber
en ett et den det de i pa av och om til till af fra med for ved under over
le la les l du un une et au aux sur dans par pour
""".split())


def _slug(s: str) -> str:
    return re.sub(r"[^a-z]", "", unidecode(str(s or "")).lower())


def citekey_parts(entry: dict) -> tuple[str, list[str]]:
    """
    A work's citekey base (first author's surname, or first editor's, plus
    year) and its significant title words, in order. Words with digits and
    stop words are left out.
    """
    names = entry.get("author") or []
    if not (names and isinstance(names[0], dict) and names[0].get("family")):
        names = entry.get("editor") or []
    fam = _slug(names[0].get("family", "")) if names and isinstance(names[0], dict) else ""
    year = str(entry.get("year") or entry.get("date") or "")[:4]
    year = year if re.fullmatch(r"\d{4}", year) else "nd"
    words = [w for w in re.findall(r"[a-z0-9]+", unidecode(str(entry.get("title") or "")).lower())
             if w not in _CITEKEY_STOPWORDS and not re.search(r"\d", w) and len(w) > 1]
    return (fam or "anon") + year, words


def assign_citekeys(entries: dict[str, dict], fixed: set[str] = frozenset()) -> dict[str, str]:
    """
    Citekeys for a whole bibliography, from each work's own metadata:
    surname, year and first significant title word (price2018distant). Works
    whose keys collide get their next title word added, as many times as it
    takes (skre2011inhabitantsorigins, skre2011inhabitantsactivities). Works
    whose titles run out still collide, and get a, b, c in order of their
    full titles. The keys depend only on the set of works, never on the order
    they were found. Keys in `fixed` stay as they are.

    Returns {current key: new key}.
    """
    taken = set(fixed)
    parts = {ck: citekey_parts(e) for ck, e in entries.items() if ck not in fixed}
    out = {ck: ck for ck in fixed if ck in entries}
    # group by base; within a group extend with title words until unique
    groups: dict[str, list[str]] = {}
    for ck, (base, _) in parts.items():
        groups.setdefault(base, []).append(ck)
    for base in sorted(groups):
        members = groups[base]
        n = {ck: 1 for ck in members}
        while True:
            keys = {}
            for ck in members:
                words = parts[ck][1]
                keys[ck] = base + "".join(words[:n[ck]])
            counts: dict[str, int] = {}
            for k in keys.values():
                counts[k] = counts.get(k, 0) + (1 if k not in taken else 2)
            clash = [ck for ck in members if counts[keys[ck]] > 1]
            grow = [ck for ck in clash if n[ck] < len(parts[ck][1])]
            if not grow:
                break
            for ck in grow:
                n[ck] += 1
        # what still collides (same title, no title, or a fixed key) gets a suffix
        by_key: dict[str, list[str]] = {}
        for ck in members:
            by_key.setdefault(keys[ck], []).append(ck)
        for k, cks in sorted(by_key.items()):
            cks.sort(key=lambda c: (str(entries[c].get("title") or ""), json.dumps(entries[c].get("author") or [], sort_keys=True), c))
            if len(cks) == 1 and k not in taken:
                out[cks[0]] = k
                taken.add(k)
                continue
            i = 0
            for ck in cks:
                while True:
                    i += 1
                    cand = k + _suffix(i)
                    if cand not in taken:
                        break
                out[ck] = cand
                taken.add(cand)
    return out


def _suffix(i: int) -> str:
    """1 → a, 26 → z, 27 → aa."""
    s = ""
    while i > 0:
        i, r = divmod(i - 1, 26)
        s = chr(97 + r) + s
    return s


def generate_citekey(authors: list[dict], year: str | None, editors: list[dict] | None = None) -> str:
    """
    Generate a biblatex-style citekey with disambiguation.

    Normal case (author present): lastnameyear with a/b/c suffix
      e.g. sindbæk2022 → sindbaek2022, sindbaek2022a, sindbaek2022b

    No author, editor present: first editor's surname + year
      e.g. ahola2014, barrett2012

    No author, no editor: NOAUTHOR with sequential number
      e.g. NOAUTHOR1, NOAUTHOR2, NOAUTHOR3

    Non-ASCII is transliterated for the key but preserved in the record.
    """
    # Fall back to editors if no author
    name_source = authors if (authors and authors[0].get("family")) else (editors or [])

    if name_source and name_source[0].get("family"):
        family = unidecode(name_source[0]["family"]).lower()
        family = re.sub(r"[^a-z]", "", family)
        year_str = str(year).strip()[:4] if year else "nd"
        base = f"{family}{year_str}"

        if base not in _citekey_registry:
            _citekey_registry[base] = 1
            return base
        else:
            count = _citekey_registry[base]
            _citekey_registry[base] = count + 1
            if count <= 26:
                suffix = chr(ord("a") + count - 1)
            else:
                first = chr(ord("a") + (count - 27) // 26)
                second = chr(ord("a") + (count - 27) % 26)
                suffix = first + second
            return f"{base}{suffix}"
    else:
        # No author or editor — sequential NOAUTHOR key
        n = _citekey_registry.get("__noauthor__", 0) + 1
        _citekey_registry["__noauthor__"] = n
        return f"NOAUTHOR{n}"


# =============================================================================
# JSON I/O
# =============================================================================

def write_json(data: Any, path: str | Path, indent: int = 2) -> None:
    """Write JSON with UTF-8 encoding, no ASCII escaping."""
    filepath = Path(path)
    filepath.parent.mkdir(parents=True, exist_ok=True)
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=indent)


def read_json(path: str | Path) -> Any:
    """Read a JSON file with UTF-8 encoding."""
    with open(Path(path), "r", encoding="utf-8") as f:
        return json.load(f)


# =============================================================================
# File collection
# =============================================================================

def collect_pdfs(directory: str | Path, exclude: str | Path | None = None) -> list[Path]:
    """Collect all PDF files in a directory (non-recursive)."""
    dirpath = Path(directory)
    if not dirpath.is_dir():
        raise NotADirectoryError(f"Not a directory: {directory}")
    exclude_resolved = Path(exclude).resolve() if exclude else None
    return sorted(
        p for p in dirpath.glob("*.pdf")
        if not (exclude_resolved and p.resolve() == exclude_resolved)
    )


# =============================================================================
# Graceful cancellation
# =============================================================================

_cancel_callbacks: list[Callable] = []


def register_cancel_callback(fn: Callable) -> None:
    """Register a function to call on Ctrl-C before exiting."""
    _cancel_callbacks.append(fn)


def clear_cancel_callbacks() -> None:
    """Remove all cancel callbacks."""
    _cancel_callbacks.clear()


def _sigint_handler(signum, frame):
    """Handle Ctrl-C: run registered callbacks, then exit."""
    print("\n\n⚠ Interrupted. Saving partial results...", flush=True)
    for fn in _cancel_callbacks:
        try:
            fn()
        except Exception as e:
            print(f"  Error saving partial state: {e}", file=sys.stderr)
    print("  Partial results saved. Exiting.", flush=True)
    sys.exit(130)


def install_signal_handler():
    """Install the SIGINT handler for graceful cancellation."""
    signal.signal(signal.SIGINT, _sigint_handler)


# =============================================================================
# LLM calls
# =============================================================================
#
# Every module sends its prompts through llm_request(), so all calls share one
# set of settings and one answer cache:
#   - reasoning is switched off in the request (Qwen3 models served by
#     llama.cpp ignore /no_think and otherwise spend the token budget thinking)
#   - temperature and seed come from the config (detection_temperature, seed)
#   - each answer is stored on disk under a hash of the model, the settings and
#     the prompt, so a rerun reproduces the same answers and costs nothing
#   - JSON is read with strict=False, since the LLM copies control characters
#     from the PDF text into its strings, and those characters are then removed

_llm_cache_dir: Path | None = None
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def set_llm_cache_dir(path: str | Path | None) -> None:
    """Directory for the LLM answer cache; None switches caching off."""
    global _llm_cache_dir
    _llm_cache_dir = Path(path) if path else None
    if _llm_cache_dir:
        _llm_cache_dir.mkdir(parents=True, exist_ok=True)


def clean_control_chars(value):
    """Remove control characters (other than tab and newlines) from every string."""
    if isinstance(value, str):
        return _CTRL_RE.sub("", value)
    if isinstance(value, list):
        return [clean_control_chars(v) for v in value]
    if isinstance(value, dict):
        return {k: clean_control_chars(v) for k, v in value.items()}
    return value


_llm_errors_seen: set[str] = set()


import threading as _threading
_llm_tls = _threading.local()


def llm_failures(reset: bool = False) -> int:
    """LLM requests that failed in this thread since the last reset. Each
    worker extracts one paper at a time, so the count belongs to that paper."""
    n = getattr(_llm_tls, "failed", 0)
    if reset:
        _llm_tls.failed = 0
    return n


def _llm_failed(msg: str) -> None:
    """Log each distinct LLM failure once as a warning, so a wrong URL, model
    name or backend shows up instead of silently empty results."""
    _llm_tls.failed = getattr(_llm_tls, "failed", 0) + 1
    short = msg[:160]
    if short not in _llm_errors_seen:
        _llm_errors_seen.add(short)
        logging.getLogger(__name__).warning("LLM request failed: %s", msg)


def llm_request(
    prompt: str,
    base_url: str,
    model: str,
    backend: str = "ollama",
    timeout: int = 300,
    max_tokens: int = 8192,
    temperature: float = 0.0,
    seed: int | None = 42,
) -> str | None:
    """Send one prompt and return the answer text, from the cache when present."""
    import hashlib
    import requests

    key = hashlib.sha256(json.dumps(
        [model, backend, max_tokens, temperature, seed, prompt], ensure_ascii=False
    ).encode("utf-8")).hexdigest()
    cache_file = _llm_cache_dir / key[:2] / f"{key}.json" if _llm_cache_dir else None
    if cache_file and cache_file.exists():
        try:
            return json.loads(cache_file.read_text(encoding="utf-8"))["answer"]
        except Exception:
            pass

    try:
        if backend == "llama_server":
            body = {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "chat_template_kwargs": {"enable_thinking": False},
            }
            if seed is not None:
                body["seed"] = seed
            resp = requests.post(f"{base_url}/v1/chat/completions", json=body, timeout=timeout)
            if resp.status_code != 200:
                _llm_failed(f"{base_url}: HTTP {resp.status_code} {resp.text[:200]}")
                return None
            choices = resp.json().get("choices", [])
            answer = choices[0].get("message", {}).get("content", "") if choices else ""
        else:
            options = {"temperature": temperature, "num_predict": max_tokens}
            if seed is not None:
                options["seed"] = seed
            resp = requests.post(
                f"{base_url}/api/generate",
                json={"model": model, "prompt": prompt, "stream": False, "think": False, "options": options},
                timeout=timeout,
            )
            if resp.status_code != 200:
                _llm_failed(f"{base_url}: HTTP {resp.status_code} {resp.text[:200]}")
                return None
            answer = resp.json().get("response", "")
    except Exception as e:
        _llm_failed(f"{base_url}: {e}")
        return None

    answer = re.sub(r"<think>[\s\S]*?</think>", "", answer or "")
    answer = re.sub(r"<think>[\s\S]*$", "", answer).strip()
    if cache_file and answer:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps({"model": model, "answer": answer}, ensure_ascii=False), encoding="utf-8")
    return answer


def parse_llm_json(answer: str | None, expect: type = list):
    """
    Read a JSON array (expect=list) or object (expect=dict) from an LLM answer:
    the whole answer, the answer without code fences, or the first bracketed
    span. Returns None when no reading gives the expected type.
    """
    if not answer:
        return None
    raw = answer.strip()
    candidates = [raw, re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.MULTILINE).strip()]
    pattern = r"\[[\s\S]*\]" if expect is list else r"\{[\s\S]*\}"
    m = re.search(pattern, raw)
    if m:
        candidates.append(m.group(0))
    for text in candidates:
        try:
            result = json.loads(text, strict=False)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(result, expect):
            return clean_control_chars(result)
    return None


def llm_settings(llm_config: dict, model_key: str = "model") -> dict:
    """Request settings from the LLM config, shared by every module."""
    return {
        "base_url": llm_config.get("base_url", "http://localhost:11434"),
        "model": llm_config.get(model_key) or llm_config.get("model", "qwen3.5:35b"),
        "backend": llm_config.get("backend", "ollama"),
        "timeout": llm_config.get("timeout", 300),
        "max_tokens": llm_config.get("detection_max_tokens", 8192),
        "temperature": llm_config.get("detection_temperature", 0.0),
        "seed": llm_config.get("seed", 42),
    }


# =============================================================================
# Shared bibliographic helpers
# =============================================================================

def extract_year(date_str: str) -> str:
    """Extract a 4-digit year from a date string. Returns empty string if none found."""
    import re
    m = re.search(r"\b((?:19|20)\d{2})\b", str(date_str))
    return m.group(1) if m else ""


def norm_author(name: str) -> str:
    """
    Normalise an author surname for deduplication.

    For Cyrillic names, applies ALA-LC transliteration via domovyk before
    unidecode, so Cyrillic characters produce meaningful Latin equivalents
    rather than empty strings. Falls back to unidecode for all other scripts.

    Examples:
        "Sindbæk"      → "sindbaek"
        "de Vries"     → "devries"
        "Müller"       → "muller"
        "Непомнящий"   → "nepomniashchii" (via domovyk ALA-LC)
        "Коваленко"    → "kovalenko"
    """
    import re as _re
    import unicodedata as _ud

    if not name:
        return ""

    # Detect Cyrillic content
    if any('\u0400' <= c <= '\u04FF' for c in name):
        try:
            from domovyk import translit as _domovyk_translit
            try:
                transliterated = _domovyk_translit.transliterate(name, 'rus')
            except Exception:
                transliterated = _domovyk_translit.transliterate(name, 'ukr')
            name = transliterated
        except ImportError:
            pass  # Fall through to unidecode

    return _re.sub(r"[^a-z]", "", unidecode(name).lower())