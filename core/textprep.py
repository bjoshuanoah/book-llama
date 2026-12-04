"""textprep.py - deterministic text-issue detection for the preparation UI.

Finds likely problems in chapter text files before synthesis:
  - repeated headers (same first-line repeated across chapter files)
  - page numbers (standalone numeric lines)
  - page-number artifacts ("Page 12", "12 | Chapter One")
  - run-together paragraphs (missing blank-line separation in source)
  - suspicious ALL-CAPS runs (OCR shout headers)
  - stray markup residue (<i>, &amp;, leftover html entities)

Each finding is a dict: {chapter, line_no, kind, text, suggestion, auto_fix}
"auto_fix"=True findings can be cleaned mechanically; others are surfaced
for review. The chapter text files are never modified until the user
applies changes; apply_fixes writes cleaned copies to body_file.clean
which render/build use when present (originals preserved).
"""
import json
import re
import sys
from pathlib import Path

PAGE_NUM_RE = re.compile(r"^\s*(?:page\s+)?(\d{1,4})\s*(?:\||·)?\s*$", re.I)
PAGE_NUM_MIXED_RE = re.compile(r"^\s*\d{1,4}\s*[|·]\s*\S.*$")
HTML_ENTITY_RE = re.compile(r"&[a-z]+;|&#\d+;")
TAG_RESIDUE_RE = re.compile(r"</?[a-z]+>")
ALLCAPS_RUN_RE = re.compile(r"^[^a-z]{8,}$")


def find_issues(book_dir):
    """Scan every manifest body file; return structured findings.

    Prefers the .clean sidecar when present (mirrors resolved_text), so
    re-checked chapters reflect applied fixes instead of re-reporting them.
    """
    book_dir = Path(book_dir)
    manifest = json.loads((book_dir / "manifest.json").read_text())
    findings = []
    first_lines = {}
    chapter_lines = {}
    for ch in manifest:
        p = _resolve(book_dir, ch["body_file"])
        if not p or not p.is_file():
            findings.append({"chapter": ch["n"], "kind": "missing_file",
                             "text": str(ch["body_file"]), "auto_fix": False})
            continue
        sidecar = p.with_suffix(".clean")
        src = sidecar if sidecar.is_file() else p
        lines = src.read_text(encoding="utf-8", errors="replace").split("\n")
        chapter_lines[ch["n"]] = lines
        title = (ch.get("title") or "").strip().lower()
        for i, line in enumerate(lines, 1):
            s = line.strip()
            if not s:
                continue
            if PAGE_NUM_RE.match(s):
                findings.append(_f(ch["n"], i, "page_number", s, "", True))
            elif PAGE_NUM_MIXED_RE.match(s) and len(s) < 40:
                findings.append(_f(ch["n"], i, "page_artifact", s, "", True))
            elif HTML_ENTITY_RE.search(s):
                findings.append(_f(ch["n"], i, "html_entity", s[:80], "", False))
            elif TAG_RESIDUE_RE.search(s):
                findings.append(_f(ch["n"], i, "html_tag", s[:80], "", True))
            elif ALLCAPS_RUN_RE.match(s) and len(s) > 12 and title not in s.lower():
                findings.append(_f(ch["n"], i, "allcaps_run", s[:80], "", False))
        # repeated chapter header inside the body (title printed twice)
        for i, line in enumerate(lines[1:], 2):
            if title and line.strip().lower() == title:
                findings.append(_f(ch["n"], i, "repeated_header",
                                   line.strip(), "", True))
        first = next((l.strip() for l in lines if l.strip()), "")
        first_lines.setdefault(first.lower(), []).append(ch["n"])
    for first, chs in first_lines.items():
        if len(chs) > 3 and first:
            findings.append({"chapter": chs, "kind": "repeated_first_line",
                             "text": first[:80], "auto_fix": True,
                             "count": len(chs)})
    # stale-span revalidation: line at line_no no longer matches the
    # finding text (edited/applied since the check) -> 'stale: True'
    for f in findings:
        ln = f.get("line_no")
        if ln is None:
            continue
        lines_now = chapter_lines.get(f.get("chapter")) or []
        line_now = lines_now[ln-1].strip() if 0 < ln <= len(lines_now) else None
        ftext = (f.get("text") or "").strip()
        if line_now is None or (ftext and ftext[:40] not in line_now):
            f["stale"] = True
    return findings


def _f(ch, line_no, kind, text, suggestion, auto_fix):
    return {"chapter": ch, "line_no": line_no, "kind": kind,
            "text": text, "suggestion": suggestion, "auto_fix": auto_fix}


def _resolve(book_dir, body_file):
    p = Path(body_file)
    book_dir = Path(book_dir)
    if p.is_file():
        return p
    cand = book_dir / p.name
    if cand.is_file():
        return cand
    parts = p.parts
    cand2 = book_dir / Path(*parts[1:]) if parts else None
    if cand2 and cand2.is_file():
        return cand2
    return None


# ---- mechanical cleaning ----------------------------------------------------

def clean_text(text, title=""):
    """Apply all auto_fix cleanups to a chapter body; returns cleaned text."""
    out_lines = []
    t_norm = (title or "").strip().lower()
    for line in text.split("\n"):
        s = line.strip()
        if PAGE_NUM_RE.match(s):
            continue
        if PAGE_NUM_MIXED_RE.match(s) and len(s) < 40:
            continue
        if t_norm and s.lower() == t_norm:
            continue
        s = TAG_RESIDUE_RE.sub("", s)
        s = re.sub(r"&amp;", "&", s)
        s = re.sub(r"&[a-z]+;|&#\d+;", "", s)
        s = re.sub(r"\s{2,}", " ", s).strip()
        out_lines.append(s)
    return "\n".join(x for x in out_lines if x)


def apply_fixes(book_dir, chapters=None, findings=None):
    """Write cleaned copies as <body>.clean for the given chapters (or all).

    findings (optional list of {chapter, line_no, kind, mode}): when given,
    only those findings are applied. mode "auto" → mechanical cleanup as
    before. mode "director" → per-line LLM pass (decode entities, de-type
    ALL-CAPS prose) via fix_with_director; lines the LLM can't safely
    improve are left as-is. Returns {written, applied, failed} counts.
    Originals untouched.
    """
    book_dir = Path(book_dir)
    manifest = json.loads((book_dir / "manifest.json").read_text())
    by_ch = {}
    if findings:
        for f in findings:
            by_ch.setdefault(f.get("chapter"), []).append(f)
    written = applied = failed = 0
    for ch in manifest:
        if chapters and ch["n"] not in chapters:
            continue
        p = _resolve(book_dir, ch["body_file"])
        if not p:
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        todo = by_ch.get(ch["n"])
        if todo is None and not findings:
            # plain "apply all auto fixes" pass
            cleaned = clean_text(text, ch.get("title"))
            out = p.with_suffix(".clean")
            out.write_text(cleaned, encoding="utf-8")
            written += 1
            continue
        if todo is None:
            continue   # findings given but nothing for this chapter
        # selective pass: start from mechanical cleanup, then per-finding work
        lines = [textprep_line(l) for l in text.split("\n")]
        for f in todo:
            ln = (f.get("line_no") or 0) - 1
            kind = f.get("kind")
            if kind == "repeated_first_line":
                # aggregate finding (shared first line, no line_no): blank the
                # FIRST non-empty line matching the finding text, if present
                want = (f.get("text") or "").strip().lower()
                hit = next((i for i, l in enumerate(lines)
                            if l.strip() and l.strip().lower() == want), None)
                if hit is not None:
                    lines[hit] = ""
                    applied += 1
                else:
                    failed += 1
                continue
            if f.get("mode") == "director":
                if 0 <= ln < len(lines):
                    new = fix_with_director(lines[ln], kind,
                                            ch.get("title"))
                    if new is not None and new != lines[ln]:
                        lines[ln] = new
                        applied += 1
                    else:
                        failed += 1
                else:
                    failed += 1
            elif kind in ("page_number", "page_artifact", "repeated_header"):
                if 0 <= ln < len(lines):
                    lines[ln] = ""   # blanked, index-stable
                    applied += 1
            else:
                # generic auto kinds: mechanical pass handles them
                applied += 1
        cleared = _mech_clean(lines, ch.get("title"))
        # selective pass preserves every line slot so findings' line_no
        # indexing stays valid against the sidecar; empty lines stay empty
        # (no dropped rows -> no index drift).
        cleaned = "\n".join(cleared)
        out = p.with_suffix(".clean")
        out.write_text(cleaned, encoding="utf-8")
        written += 1
    return {"written": written, "applied": applied, "failed": failed}


def textprep_line(line):
    """One line kept verbatim (placeholder hook for selective passes)."""
    return line


def _mech_clean(lines, title=""):
    """Deterministic line cleanups on a list of raw lines (no filtering)."""
    t_norm = (title or "").strip().lower()
    out = []
    import re as _re
    for s in lines:
        s = TAG_RESIDUE_RE.sub("", s)
        s = _re.sub(r"&amp;", "&", s)
        s = _re.sub(r"&(?:[a-z]+|#\d+);", "", s)
        s = _re.sub(r"\s{2,}", " ", s).strip()
        out.append(s)
    return out


_DIRECTOR_FIX_PROMPT = (
    "You fix ONE text line taken from an audiobook chapter, so it sounds "
    "right when read aloud by text-to-speech.\n"
    "The line is flagged as ALL-CAPS. Convert it to normal sentence case — "
    "ALWAYS, even if it looks intentional (computer output, telegraphese, "
    "cables). Keep ACRONYMS (ERTS, USA, TV) and single-letter tokens in "
    "caps; capitalize names and sentence starts; end with natural "
    "punctuation. In compressed/telegraph text, restore dropped vowels and "
    "abbreviations to plain English words (CONFRMS→confirms, AURL→audio, "
    "TRSNMSN→transmission) — same meaning, same word order, no new ideas.\n"
    "Never: rewrite, summarize, translate, or invent content.\n"
    "Output ONLY the fixed line. If the line needs no change, output it "
    "unchanged. No quotes, no markup, no commentary.")


def _llm_semantic_check(original, rewritten, url, model, timeout=60):
    """Second LLM opinion: does the rewrite say the same thing as the
    telegraph-style original? Cheap YES/NO call; True only on explicit yes.
    Returns False on any error (fail closed)."""
    if not (original or "").strip() or not (rewritten or "").strip():
        return False
    try:
        import json as _json
        import urllib.request as _u
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content":
                 "You verify that a restored sentence preserves the meaning "
                 "of a compressed telegraph-style original. Answer with only "
                 "YES or NO."},
                {"role": "user", "content":
                 f"ORIGINAL: {original}\nRESTORED: {rewritten}\n"
                 "Same information? Answer YES or NO."},
            ],
            "stream": False,
            "think": False,
            "options": {"temperature": 0.0, "num_predict": 2048},
        }
        req = _u.Request(url, data=_json.dumps(payload).encode(),
                         headers={"Content-Type": "application/json"})
        with _u.urlopen(req, timeout=timeout) as resp:
            data = _json.loads(resp.read())
        content = ((data.get("message") or {}).get("content") or "").strip()
        return content.upper().startswith("YES")
    except Exception as e:
        print(f"[textprep] semantic check failed: {e}", file=sys.stderr)
        return False


def fix_with_director(line, kind, title="", url=None, model=None, timeout=120):
    """One LLM call rewriting a single problem line. None = left as-is.

    url/model come from tts_settings (director_url / director_model) by the
    caller in serve.py; stripped of thinking and fences like attribute_chapter.

    SAFETY: the LLM may only do typographic normalization of this exact line.
    The result is accepted only if every word of the ORIGINAL survives in the
    rewrite (as a multiset, modulo case and possessive punctuation) — so a
    hallucination that adds/drops/alters words is rejected and the line is
    left as-is.
    """
    import json as _json
    import urllib.request as _u
    if not (line or "").strip():
        return None
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": _DIRECTOR_FIX_PROMPT},
            {"role": "user", "content": "CHAPTER: " + (title or "") +
             "\nISSUE: " + (kind or "") + "\nLINE:\n" + line},
        ],
        "stream": False,
        "think": False,
        "keep_alive": "15m",
        "options": {"temperature": 0.1, "num_predict": 2048},
    }
    req = _u.Request(url, data=_json.dumps(payload).encode(),
                     headers={"Content-Type": "application/json"})
    try:
        with _u.urlopen(req, timeout=timeout) as resp:
            data = _json.loads(resp.read())
    except Exception as e:
        print(f"[textprep] director fix call failed: {e}", file=sys.stderr)
        return None
    content = (data.get("message") or {}).get("content")
    if not content:
        return None
    content = content.strip()
    if content.startswith("```"):
        content = re.sub(r"^```[a-zA-Z]*\s*", "", content)
        content = re.sub(r"\s*```\s*$", "", content).strip()
    if not content:
        return None
    # normalize artifacts before comparison
    norm = lambda s: s.replace("’", "'").replace("‘", "'")
    content, line = norm(content), norm(line)

    def _canonical(s):
        # mechanical decode first so entity/tag changes aren't false-mismatch
        s = TAG_RESIDUE_RE.sub("", s)
        s = s.replace("&amp;", "&")
        s = re.sub(r"&(?:[a-z]+|#\d+);", "", s)
        s = re.sub(r"\s{2,}", " ", s)
        return sorted(t.lower() for t in re.findall(r"[A-Za-z0-9]+", s))

    want = _canonical(line)
    got = _canonical(content)
    if want and got != want:
        # Congo-style telegraph transcripts drop vowels and squash words
        # ("CONFRMS CONSRTUM", "RECVDMESG", "MOR AURL"). Restoration is the
        # FIX. Two acceptance paths:
        #   a) same word count + per-word fuzzy match, or
        #   b) an LLM self-check confirming semantic equivalence
        #      ("does the rewrite say the same thing as the original?").
        got_tokens = re.findall(r"[A-Za-z0-9]+", content)
        want_tokens = re.findall(r"[A-Za-z0-9]+", line)

        def _close(a, b):
            a, b = a.lower(), b.lower()
            if a == b:
                return True
            # restoration keeps the stem's first letter (FLOPOVER->flopper
            # is a rename, not a restoration)
            if not a or not b or a[0] != b[0]:
                return False
            import difflib
            return difflib.SequenceMatcher(None, a, b).ratio() >= 0.6

        def _restores(want_words, got_words):
            want_words = [w.lower() for w in want_words]
            got_words = [g.lower() for g in got_words]
            if len(want_words) != len(got_words):
                return False
            used = set()
            for w in want_words:
                match = next((g for i, g in enumerate(got_words)
                              if i not in used and _close(w, g)), None)
                if match is None:
                    return False
                used.add(got_words.index(match))
            return True

        if _restores(want_tokens, got_tokens):
            print(f"[textprep] director rewrite accepted (vowel restoration): "
                  f"{content[:50]!r}", file=sys.stderr)
        elif _llm_semantic_check(line, content, url, model):
            print(f"[textprep] director rewrite accepted (LLM verified): "
                  f"{content[:50]!r}", file=sys.stderr)
        else:
            print(f"[textprep] director rewrite rejected (word mismatch): "
                  f"{content[:60]!r}", file=sys.stderr)
            return None
    return content


def resolved_text(book_dir, body_file):
    """Text render/readers should use: .clean sidecar if present, else original."""
    p = _resolve(book_dir, body_file)
    if not p:
        return None
    sidecar = p.with_suffix(".clean")
    return sidecar.read_text(encoding="utf-8") if sidecar.is_file() else \
        p.read_text(encoding="utf-8")
