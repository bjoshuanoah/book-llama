"""bookcast.py - book JSON: deterministic segment tree, cast, lexicon.

A layer over render.py's chapter text files. The book book.json lives in the
book dir next to manifest.json and survives re-renders; renders read it
(voice assignments, pronunciation, delivery cues) and extend it (audio refs).

Invariants:
  - Segments are derived deterministically (sentence splits). A segment's
    `hash` is sha1 of its text; LLM output keyed by hash survives
    re-splits only if text is unchanged. Deterministic ids: {ch}.{ss}
  - The attribution LLM is a LABELER: segment texts it receives come back
    verbatim in output; labels are applied by matching hash sequence, so a
    misbehaving LLM cannot rewrite prose.
  - speaker: null = narration (default narrator voice). speaker is a cast
    member id. Uncertain attribution => speaker stays null + "uncertain": true
    for UI review.
  - audio fields are filled by render.py; they are advisory (chapter.mp3 /
    book.m4b remain the feed artifacts).
"""
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.request
from pathlib import Path

BOOK_JSON = "book.json"

# ---- pronunciation lexicon helpers -----------------------------------------

# Cheap heuristics for candidate detection (LLM refines later):
#  - ALLCAPS acronyms 2-5 letters: NASA, NATO (but not I, IT, OK common words)
#  - capitalized rare words (Heuristic: starts uppercase, mid-sentence, not a
#    common word) — LLM pass produces the real list; this is the fast pass.
COMMON_EN = {
    "the", "a", "an", "and", "or", "but", "not", "no", "yes", "it", "its",
    "he", "she", "they", "them", "his", "her", "their", "was", "were", "is",
    "are", "be", "been", "to", "of", "in", "on", "at", "by", "for", "with",
    "from", "as", "that", "this", "these", "those", "there", "then", "than",
    "so", "if", "when", "while", "we", "our", "us", "you", "your", "my",
    "me", "him", "i", "chapter", "prologue", "epilogue", "part", "book",
    "mr", "mrs", "ms", "dr", "sir", "madam", "lady", "lord", "captain",
    "general", "colonel", "sergeant", "professor",
}
ACRONYM_RE = re.compile(r"\b[A-Z]{2,5}\b")


def candidate_terms(text):
    """Fast heuristic term candidates for pronunciation review."""
    cands = set()
    for m in ACRYONYM_RE.finditer(text) if False else ACRONYM_RE.finditer(text):
        w = m.group(0)
        if w.lower() not in COMMON_EN and not (len(w) <= 2):
            cands.add(w)
    return sorted(cands)


# ---- segment skeleton -------------------------------------------------------

SENT_SPLIT = re.compile(r"(?<=[.!?])\s+")


def split_sentences(text):
    parts = SENT_SPLIT.split(text.replace("\n", " "))
    return [p.strip() for p in parts if p.strip()]


def seg_hash(text):
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def sha_short(obj):
    return hashlib.sha1(json.dumps(obj, sort_keys=True).encode()).hexdigest()[:12]


def build_skeleton(book_dir, chapters):
    """chapters: manifest list [{n, title, body_file}] -> segments list."""
    book_dir = Path(book_dir)
    segs = []
    for ch in chapters:
        body_path = Path(ch["body_file"])
        if not body_path.is_file():
            # manifest may predate an absolute path convention: try
            # book_dir-relative, then stripping a duplicated book dir name
            cand = book_dir / body_path
            if cand.is_file():
                body_path = cand
            else:
                base = book_dir / body_path.name
                if base.is_file():
                    body_path = base
                else:
                    parts = body_path.parts
                    if parts and (book_dir / Path(*parts[1:])).is_file():
                        body_path = book_dir / Path(*parts[1:])
        body = body_path.read_text(encoding="utf-8")
        # sentence-granularity segments: fine enough for per-dialogue speaker
        # labels; render chunks aggregate the labels of contained segments.
        for idx, s in enumerate(split_sentences(body), start=1):
            segs.append(_seg(ch["n"], idx, s))
    return segs


def _seg(ch, idx, text):
    return {"id": f"ch{ch}.{idx}", "chapter": ch, "text": text,
            "hash": seg_hash(text), "speaker": None, "uncertain": False,
            "emotion": "calm", "intensity": None, "pause_after": 0,
            "audio": None, "offset": None, "duration": None}


_BOOK_LOCKS = {}          # book_dir -> threading.Lock, created lazily
_BOOK_LOCKS_GUARD = threading.Lock()


def _book_lock(book_dir):
    key = str(Path(book_dir))
    with _BOOK_LOCKS_GUARD:
        return _BOOK_LOCKS.setdefault(key, threading.Lock())


def save_book(book_dir, book):
    book["updated"] = time.time()
    data = json.dumps(book, indent=2)
    p = Path(book_dir) / BOOK_JSON
    # serialize writers per book + atomic replace so a concurrent reader
    # never sees a half-written file (a torn read used to reset scanned
    # attribution state).
    with _book_lock(book_dir):
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(data)
        os.replace(str(tmp), str(p))


def load_book(book_dir):
    """Load book.json, or None when the file is missing.

    A CORRUPT file (truncated/garbage) is not silently treated as missing:
    it raises, so callers never blur a salvage-able store into 'no book'
    and overwrite it with an empty cast. Callers that genuinely want a
    fresh skeleton must delete/rotate the corrupt file explicitly.
    """
    p = Path(book_dir) / BOOK_JSON
    if p.is_file():
        with _book_lock(book_dir):
            return json.loads(p.read_text())   # raises on corrupt
    return None


def init_book(book_dir, default_profile=""):
    """Create or refresh book.json; preserves labels for unchanged segments."""
    book_dir = Path(book_dir)
    manifest = json.loads((book_dir / "manifest.json").read_text())
    segs = build_skeleton(book_dir, manifest)
    try:
        book = load_book(book_dir)
    except json.JSONDecodeError as e:
        # corrupt store: rotate it aside with its content so nothing is
        # silently destroyed, then start a fresh skeleton. Loud, obvious.
        p = book_dir / BOOK_JSON
        raw = p.read_bytes()
        stamp = time.strftime("%Y%m%d-%H%M%S")
        (book_dir / f"{BOOK_JSON}.corrupt-{stamp}").write_bytes(raw)
        print(f"[bookcast] {book_dir.name}: book.json corrupt ({e}); "
              f"saved copy as book.json.corrupt-{stamp}", file=sys.stderr)
        book = None
    book = book or {
        "version": 1,
        "created": time.time(),
        "updated": time.time(),
        "cast": {},        # cid -> {name, aliases[], profile, notes}
        "lexicon": {},     # term -> {pron, approved}
        "chapters": [],    # per-chapter ledger notes + attribution state
        "segments": [],
    }
    by_hash = {}
    for s in book.get("segments", []):
        h = s.get("hash")
        if h:
            by_hash.setdefault(h, []).append(s)
    # preserve labels onto identical text; flag drifted ones for re-attribution
    new_segs = []
    for s in segs:
        matches = by_hash.pop(s["hash"], None)
        if matches:
            for k in ("speaker", "uncertain", "emotion", "intensity",
                      "pause_after", "audio", "offset", "duration"):
                if matches[0].get(k) is not None:
                    s[k] = matches[0][k]
        else:
            # text changed or new: audio refs are invalid
            s.update({"audio": None, "offset": None, "duration": None})
        new_segs.append(s)
    book["segments"] = new_segs
    book.setdefault("manifest", manifest)
    book["updated"] = time.time()
    # atomic + locked, same contract as save_book: an unlocked non-atomic
    # write here raced concurrent readers and zeroed out casts.
    with _book_lock(book_dir):
        p = book_dir / BOOK_JSON
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(book, indent=2))
        os.replace(str(tmp), str(p))
    return book


# NOTE: save_book is defined ONCE (line ~124, atomic + locked). A duplicate
# definition used to sit here; "last def wins" at import time made it shadow
# the atomic version, so every save went through a plain write_text and
# concurrent readers torn-read book.json, wiping casts. Do not re-add a
# second save_book.

# ---- cast -------------------------------------------------------------------

def upsert_cast(book, name, aliases=None, profile=None):
    cid = name.strip().lower().replace(" ", "_")
    entry = book["cast"].setdefault(cid, {"name": name.strip(), "aliases": []})
    for a in (aliases or []):
        a = a.strip()
        if a and a not in entry["aliases"]:
            entry["aliases"].append(a)
    if profile is not None:
        entry["profile"] = profile or None
    return cid


def voice_for_speaker(book, cid, default_profile=None):
    """Resolve a speaker's voice: saved-profile slug OR inline voice settings.

    A cast entry may carry either:
      entry["profile"]        -> saved profile slug (settings/voice_profiles)
      entry["profile_inline"] -> {engine, voice, model, instruct, seed}
    Inline wins when both exist; caller resolves dicts via narrate(profile=).
    """
    entry = book["cast"].get(cid) or {}
    if entry.get("profile_inline"):
        return entry["profile_inline"]
    return entry.get("profile") or default_profile


_PSEUDO_SPEAKERS = {"narrator", "unsure", "unknown",
                    "narration", "narrator_default"}


def speaker_counts(book):
    """{speaker_token: segment_count} over attributed, non-null speakers.

    Pseudo-speakers written by older scans ('narrator' = narration labeled
    as a speaker, 'unsure' = uncertain fallback token) are narration, not
    characters, so they never enter cast stats or the merge."""
    import collections
    return collections.Counter(
        s["speaker"] for s in book.get("segments", [])
        if s.get("speaker") and s["speaker"] not in _PSEUDO_SPEAKERS)


def _cid_of_token(token, cast):
    """cast cid whose name/aliases contain this speaker token (normalized);
    None when no member claims it."""
    if not token:
        return None
    t = _speaker_token(token) or token
    for cid, c in cast.items():
        names = [_speaker_token(c.get("name") or ""),
                 *( (_speaker_token(a) or "") for a in c.get("aliases", []))]
        # normalized token match both directions: 'peter_elliot' vs 'peter'
        if any(t == n or (n and (t in n or n in t)) or
               n and n.replace("_","") == t.replace("_","")
               for n in names if n):
            return cid
    return None


def _name_pair_folds(a, b):
    """True when two normalized speaker tokens look like the same person:
    fuzzy ratio >= 0.86, or one contains the other (>=4 chars), or they
    share a >=6-char prefix with length diff <= 7. Guards against
    accidental folds across genuinely different names."""
    import difflib
    if not a or not b:
        return False
    if a == b:
        return True
    common = os.path.commonprefix([a, b])
    longest, shortest = max(len(a), len(b)), min(len(a), len(b))
    contained = (a in b) or (b in a)
    fuzzy = difflib.SequenceMatcher(None, a, b).ratio() >= 0.86
    return (fuzzy
            or (contained and shortest >= 4)
            or (len(common) >= 6 and longest - shortest <= 7))


def sync_cast_from_merge(book, merged_characters):
    """Persist an LLM-consolidated character list into book cast + remap
    segment speakers to canonical cids. Returns (#characters, #remapped)."""
    cast = book.setdefault("cast", {})
    for c in merged_characters or []:
        if not (c.get("name") or "").strip():
            continue
        upsert_cast(book, c["name"], c.get("aliases") or None, None)
    # deterministic fold: a character whose name/aliases is a superstring of
    # another's is the same person ("Ross" ⊂ "Karen Ross"); keep the entry
    # with the LONGER name and merge aliases.
    names = sorted(cast.keys(), key=lambda k: -len(k))
    removed = set()
    for i, a in enumerate(names):
        if a in removed:
            continue
        for b_key in names[i + 1:]:
            if b_key in removed:
                continue
            A, B = cast[a], cast[b_key]
            a_names = {_speaker_token(A.get("name") or ""),
                       *(_speaker_token(x) for x in A.get("aliases", []))}
            b_names = {_speaker_token(B.get("name") or ""),
                       *(_speaker_token(x) for x in B.get("aliases", []))}
            # subset rule: every b-token claimed by a, every b-token
            # substring-contained in some a-token ('mayor_of_district_12'
            # inside 'the_mayor_of_district_12'), or a name-pair fold:
            # fuzzy ratio >= 0.86, or shared prefix >= 6 with length
            # diff <= 7 (Claudius Templesmith / Claudius Tempustus).
            a_name_token = _speaker_token(A.get("name") or "")
            b_name_token = _speaker_token(B.get("name") or "")
            if b_names and (
                b_names <= a_names
                or (a_name_token and b_name_token
                    and _name_pair_folds(a_name_token, b_name_token))
                or all(any(t and (t in n or n in t) for n in a_names)
                       for t in b_names if t)
            ):
                A["aliases"] = list({*(A.get("aliases") or []),
                                     B.get("name") or "", *(B.get("aliases") or [])})
                A["aliases"] = [x for x in A["aliases"] if x and x != b_key]
                removed.add(b_key)
                for s in book.get("segments", []):
                    if s.get("speaker") == b_key:
                        s["speaker"] = a
    for k in removed:
        cast.pop(k, None)
    # remap: speaker token -> character cid that claims it
    claimed = {}
    for cid, c in cast.items():
        for a in ([_speaker_token(c.get("name") or "")] +
                  [_speaker_token(a) for a in c.get("aliases", [])]):
            if a:
                claimed[a] = cid
    remapped = 0
    unmatched = []
    for s in book.get("segments", []):
        t = s.get("speaker")
        if not t or t in _PSEUDO_SPEAKERS:
            continue
        tok = _speaker_token(t) or t
        cid = claimed.get(tok) or _cid_of_token(tok, cast)
        if cid and cid != t:
            s["speaker"] = cid
            remapped += 1
        elif cid:
            claimed[tok] = cid
        elif tok not in unmatched:
            unmatched.append(tok)
    return (len(cast), remapped, unmatched)


_MERGE_PROMPT = """You consolidate speaker labels from an audiobook character scan.
LABELS (frequency count in front):
%s

Produce the real CHARACTERS. Rules:
- Merge every label into its canonical character: e.g. "peter_elliot" is the
  protagonist Peter Elliot -> labels peter, elliot, peter_elliot all belong to
  that ONE character. Duplicate tokens split across formats (Karen Ross /
  karen / karen_ross) are the same person.
- EXCLUDE non-characters: unnamed speakers (unknown, unnamed, unknown_male,
  unknown_voice, he, she, i, the_girl), institutions/devices, and one-off
  background roles that barely speak.
- Anthropic or animal characters that get their own voice (a signing gorilla,
  an AI) count as characters.
- Every label MUST be claimed by exactly one output character's name or one
  of its aliases (normalize: lowercase, spaces->underscores), unless you
  excluded it as a non-character.

Output STRICT JSON:
{"characters":[{"name":"Peter Elliot","aliases":["peter","elliot","peter_elliot"]}]}
No markdown, no commentary."""


def merge_speakers_via_llm(book, url, model, timeout=240):
    """One LLM call over the scan's speaker tokens -> consolidated characters.
    Returns the parsed {"characters":[...]} or None on failure."""
    counts = speaker_counts(book)
    if not counts:
        return None
    listing = "\n".join(f"{n}x {k}" for k, n in counts.most_common())
    content = None
    try:
        payload = {
            "model": model,
            "messages": [
                {"role": "system",
                 "content": "You consolidate audiobook character data. "
                            "Output only JSON."},
                {"role": "user", "content": _MERGE_PROMPT % listing},
            ],
            "stream": False,
            "think": False,
            "options": {"temperature": 0.1, "num_predict": 8192},
        }
        req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
        content = (data.get("message") or {}).get("content")
    except Exception as e:
        print(f"[cast-sync] merge LLM call failed: {e}", file=sys.stderr)
        return None
    if content:
        content = content.strip()
        if content.startswith("```"):
            content = re.sub(r"^```[a-zA-Z]*\s*", "", content)
            content = re.sub(r"\s*```\s*$", "", content).strip()
    try:
        return json.loads(content or "{}")
    except Exception:
        # tolerate a ```json fence plus trailing prose: grab the outermost {...}
        m = re.search(r"\{[\s\S]*\}", content or "")
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                pass
        print(f"[cast-sync] merge returned unparsable JSON: {(content or '')[:120]!r}",
              file=sys.stderr)
        return None

# ---- attribution pass -------------------------------------------------------

SYSTEM_PROMPT = (
    "You label an audiobook passage for a narrator cast.\n"
    "Input: numbered SEGMENTS of exact prose, plus a LEDGER of known "
    "characters (name, aliases) and the default narrator.\n"
    "Output STRICT JSON: {\"segments\": [\"LABEL\", ...], \"characters\": "
    "[{\"name\": str, \"aliases\": [str], \"description\": str}]}\n"
    "labels must have exactly one entry per segment, in the same order.\n"
    "LABEL format: \"NARRATION\", \"SPEAKER: <name>\", or \"UNSURE: <name>\".\n"
    "Quoted dialogue is spoken by a character: use SPEAKER when confident "
    "(match LEDGER names/aliases or introduce via characters[]), UNSURE when "
    "not. Everything else is NARRATION.\n"
    "One segment may span a quoted EXCHANGE between two speakers. Use the "
    "prose tags to split: if a segment holds several quotes but only some "
    "are tagged, the untagged ones between two tagged sides belong to the "
    "OTHER party of the exchange — label them SPEAKER:<other> when the "
    "exchange makes the party unambiguous, else UNSURE:<other>. Example: "
    "a segment \"X:\" [q1]\" ... \"[q2] said Kruger.\" \"[q3]\" - q2 is "
    "Kruger; untagged q3 that the narration answers is the questioner.\n"
    "Never assign a tag's quoted words AND its speaker tag to different "
    "voices: the tag always names who spoke the quote it follows.\n"
    "Emotion: most prose is neutral; only explicit strong emotion matters.\n"
    "Never rewrite prose. Do not include segment text in labels."
)



def attribute_chapter(chapters_text, ledger_text, url, model, timeout=300,
                      prev_context="", next_context=""):
    """One LLM call: returns parsed JSON or None. Text carried verbatim.

    prev_context/next_context are surrounding sentences for narrative
    continuity; the model is told NOT to label them. Only chapters_text
    (numbered) is attributed.

    Sends think:false (reasoning models otherwise spend the whole budget
    thinking and come back with empty content); falls back to a plain call
    for servers that reject the parameter.
    """
    def _post(pl):
        req = urllib.request.Request(
            url, data=json.dumps(pl).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())

    ctx_prev = ("\n\nCONTEXT BEFORE (do not label these):\n" + prev_context
                if prev_context else "")
    ctx_next = ("\n\nCONTEXT AFTER (do not label these):\n" + next_context
                if next_context else "")
    base = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user",
             "content": f"LEDGER:\n{ledger_text}{ctx_prev}"
                        f"\n\nSEGMENTS:\n{chapters_text}{ctx_next}"},
        ],
        "stream": False,
        "keep_alive": "15m",
        "options": {"temperature": 0.1, "num_predict": 8192},
    }
    data = None
    try:
        data = _post({**base, "think": False})
    except Exception as e:
        msg = str(e)
        if "think" in msg.lower() and "400" in msg:
            data = _post(base)      # server rejects thinking control
        else:
            print(f"[attribute] LLM call failed: {e}", file=sys.stderr)
            return None
    msg_out = data.get("message") or {}
    content = msg_out.get("content")
    if content is None and msg_out.get("thinking"):
        print("[attribute] empty content, response consumed by 'thinking'; "
              "consider a non-reasoning director model", file=sys.stderr)
        return None
    # models often wrap JSON in a ```json ... ``` fence; strip it
    if isinstance(content, str):
        stripped = content.strip()
        if stripped.startswith("```"):
            stripped = re.sub(r"^```[a-zA-Z]*\s*", "", stripped)
            stripped = re.sub(r"\s*```\s*$", "", stripped)
            content = stripped
    try:
        return json.loads(content if content is not None else "{}")
    except Exception as e:
        preview = (content or "")[:120]
        print(f"[attribute] bad JSON from model ({e}): {preview!r}",
              file=sys.stderr)
        return None


def apply_labels(book, ch_n, segments, labels):
    """Apply positional labels; integrity = count + order (no text trust)."""
    targets = list(segments)
    if len(labels) < len(targets):
        return 0  # can't attribute positions not covered
    labels = labels[:len(targets)]  # tolerate model overshoot
    applied = 0
    for s, lab in zip(targets, labels):
        lab = (lab or "").strip()
        m = re.match(r'^"?UNSURE:\s*(.*)$', lab, re.I | re.S)
        if m:
            s["speaker"] = _speaker_token(m.group(1)) or None
            s["uncertain"] = True
            applied += 1
            continue
        m = re.match(r'^"?SPEAKER:\s*(.*)$', lab, re.I | re.S)
        if m:
            s["speaker"] = _speaker_token(m.group(1)) or None
            s["uncertain"] = False
            applied += 1
            continue
        if lab.strip().strip('"').upper().startswith("NARRATION"):
            s["speaker"] = None
            s["uncertain"] = False
            applied += 1
            continue
        s["uncertain"] = True  # unrecognized label: flag for review
    return applied


def _speaker_token(raw):
    """'Prim' -> 'prim'; keeps underscores; strips punctuation/quotes."""
    if not raw:
        return None
    return (raw.split(":")[0].strip().strip('"').strip().lower()
            .replace(" ", "_").replace('"', "") or None)


def cast_readiness(book):
    """Preflight for full-cast rendering: unresolved dialogue + profile coverage.
    Also carries 'cast_stats': per-character {count, chapters} dialogue usage."""
    unresolved = []
    cast = book.get("cast") or {}
    stats = {}
    for s in book.get("segments", []):
        sp = s.get("speaker")
        if sp and sp not in _PSEUDO_SPEAKERS:
            cid = _cid_of_token(sp, cast) or sp
            entry = stats.setdefault(cid, {"count": 0, "chapters": []})
            entry["count"] += 1
            if s["chapter"] not in entry["chapters"]:
                entry["chapters"].append(s["chapter"])
            if s.get("uncertain"):
                unresolved.append({"id": s["id"], "chapter": s["chapter"],
                                   "text": (s["text"] or "")[:120],
                                   "reason": "uncertain", "speaker": sp})
        elif s.get("uncertain"):
            unresolved.append({"id": s["id"], "chapter": s["chapter"],
                               "text": (s["text"] or "")[:120],
                               "reason": "unassigned_uncertain"})
    for entry in stats.values():
        entry["chapters"].sort()
    # Only PRIMARY characters (>= 10 dialogue lines) block the render when
    # unvoiced; minor characters fall back to the narrator voice, which is
    # exactly what you want for one-off parts.
    missing_profile = sorted(
        cid for cid, entry in stats.items()
        if entry["count"] >= 10
        and not ((cast.get(cid) or {}).get("profile")
                 or (cast.get(cid) or {}).get("profile_inline")))
    return {"attribution": book.get("attribution") or {},
            "ok": not unresolved and not missing_profile,
            "cast": {cid: (c.get("profile") or
                           ("_inline:" + ((c.get("profile_inline") or {}).get("voice")
                                          or (c.get("profile_inline") or {}).get("instruct") or "custom"))
                           ) for cid, c in cast.items()},
            "unresolved": unresolved,
            "missing_profile": missing_profile,
            "cast_stats": stats}


def segment_for_chunk(book, ch_n, chunk_text):
    """Aggregate fine (sentence) segments covered by a render chunk.

    Returns a pseudo-segment: speaker present only when ALL covered
    sentences share the same confident speaker; emotion = first explicit
    non-neutral emotion among them; pause_after from the last one.
    """
    head = (chunk_text or "").strip()[:40]
    if not head:
        return None
    tail = chunk_text.strip()[-40:]
    covered = [s for s in book.get("segments", [])
               if s["chapter"] == ch_n
               and (head in s["text"] or tail in s["text"]
                    or s["text"][:40] in chunk_text)]
    if not covered:
        return None
    speakers = {s.get("speaker") for s in covered
                if s.get("speaker") and not s.get("uncertain")}
    speaker = next(iter(speakers)) if len(speakers) == 1 else None
    emotion = next((s.get("emotion") for s in covered
                    if s.get("emotion") and s["emotion"] != "neutral"), "neutral")
    seg = {"id": covered[0]["id"], "chapter": ch_n, "text": chunk_text,
           "speaker": speaker, "uncertain": False, "emotion": emotion,
           "intensity": None, "pause_after": covered[-1].get("pause_after") or 0}
    # Mixed chunk: attributed dialogue followed by an attribution tag. The tag
    # (and any words after it) must NOT be read in the character's voice —
    # split the chunk into (voiced_head, narration_tail).
    if speaker:
        seg_voiced, seg_tail = split_voiced_tail(chunk_text, chunk_profile_slug=None)
        seg["tail_text"] = seg_tail
    return seg


_TAG_TAIL_RE = re.compile(
    r'(?P<punct>[.!?…,;:]*["””’\)]?\s*)(?P<tag>\(?[^"\n]{0,60}?\b'
    r'(?:said|asked|replied|whispered|shouted|called|answered|muttered|'
    r'murmured|growled|snapped|sighed|hissed|grunted|declined|added|began|continued|interjected|'
    r'explained|offered|suggested|insisted|agreed|conceded|lied|laughed|'
    r'whined|cried|yelled|noted|remarked|commented|declared|announced|'
    r'warned|promised|concluded|echoed|repeated|finished)\b'
    r'[^"\n]{0,120}?[.!?…]?\s*)$',
    re.IGNORECASE)


def split_voiced_tail(chunk_text, chunk_profile_slug=None):
    """Split a dialogue chunk into (voiced_head, narration_tail).

    The tail is the attribution tag run after the closing quote — e.g.
    `"Are they going to the store?" Joey said.' -> voiced: the quote WITH its
    closing `?"`; tail: 'Joey said.' Returns (chunk_text, '') when there is
    no recognizable trailing tag.
    """
    text = (chunk_text or "").strip()
    # Quote-span safety: split off a trailing attribution tag ONLY when the
    # quote in this slice is clearly finished. Two safe forms:
    #   - balanced quotes (even count), OR
    #   - odd count, but the slice ENDS with a close-quote before the tag
    #     ('Men stay away."  Kruger sighed.') — the opening quote lives in the
    #     previous slice, so the parity looks odd, yet the quote is complete.
    # Odd parity with NO trailing close-quote means the quote runs on from (or
    # into) a neighbouring slice — splitting could voice ongoing dialogue in
    # the wrong voice. Conservative: skip.
    opens = text.count('"') + text.count('“')
    odd = opens % 2 != 0
    m = _TAG_TAIL_RE.search(text)
    if not m:
        # no tag => nothing to split; odd parity is irrelevant
        return text, ""
    if odd:
        # quote may run on from a previous slice. Safe to split only if the
        # quote closes at/before the tag: a close-quote appears in the
        # pre-tag text. Otherwise the tag may sit inside ongoing dialogue.
        if not re.search(r'["”][ \s.!?…,;:()’]*$', text[:m.start('punct')] + m.group('punct').rstrip()):
            return text, ""
    # voiced head = everything up to AND including the punct group's non-space
    # part (the closing quote/punct), tail starts at the first space or '('
    punct = m.group("punct")
    punct_core = punct.rstrip()            # '?"' without trailing space
    head = text[:m.start("punct")] + punct_core
    tail = text[m.start("punct") + len(punct_core):].strip()
    if not tail:
        return text, ""
    return head, tail


def delivery_for_segment(seg):
    """(instruct, pause_ms) — neutral default, explicit only when set."""
    if not seg:
        return "", 0
    instruct = ""
    if seg.get("emotion") and seg.get("emotion") != "neutral":
        instruct = seg["emotion"]
        if seg.get("intensity"):
            instruct += f", {seg['intensity']} intensity"
    pause = seg.get("pause_after") or 0
    return instruct, pause


def ledger_text(book, upto_chapter=None):
    lines = []
    # book.json files written before the cast key existed, or wiped ones,
    # must never crash an in-flight scan.
    for cid, c in (book.get("cast") or {}).items():
        al = ", ".join(c.get("aliases", []))
        lines.append(f"- {c['name']}" + (f" (aliases: {al})" if al else ""))
    for t, v in (book.get("lexicon") or {}).items():
        if v.get("approved"):
            lines.append(f"[pron] {t} = {v['pron']}")
    return "\n".join(lines) or "(no characters known yet)"


# ---- character dossiers (spoiler-free profiles for voice casting) -----------

_DOSSIER_PROMPT = """Character dossier for an audiobook narrator cast. Use ONLY
the evidence below. Absolutely NO plot spoilers: no fates, no outcomes, no
relationships or events beyond what the shown lines themselves say.

DIALOGUE by %(cid)s:
%(snips)s

NARRATION near %(cid)s's dialogue:
%(ctx)s

Write a SHORT casting dossier (2-3 sentences, <=60 words):
- apparent gender & rough age
- nationality/accent hint if any
- personality as shown in the dialogue
- how they might sound (pitch, pacing)

If the evidence does not clearly indicate the character's own gender, use
"ambiguous" rather than guessing.

Output STRICT JSON: {"description": str, "gender": "male|female|ambiguous"}
No markdown."""


def dialogue_snippets(book, cid, per_char=6):
    """up to per_char text snippets spoken by cid, spread over the book."""
    mine = [s for s in book.get("segments", []) if s.get("speaker") == cid]
    if not mine:
        return []
    idxs = sorted({0, len(mine) // 2, len(mine) - 1,
                   max(1, len(mine) // 4), max(1, 3 * len(mine) // 4)})
    idxs = sorted(set(i for i in idxs if 0 <= i < len(mine)))
    picks = [mine[i] for i in idxs][:per_char]
    return [(s["chapter"], (s.get("text") or "")[:160]) for s in picks]


def narration_context(book, cid, cap=3, lookback=2):
    """short narration lines adjacent to cid's dialogue (context for dossier)."""
    segs = book.get("segments", [])
    out = []
    for i, sg in enumerate(segs):
        if sg.get("speaker") == cid:
            for j in range(max(0, i - lookback), min(len(segs), i + 2)):
                if not segs[j].get("speaker") and segs[j].get("text"):
                    t = segs[j]["text"][:160]
                    if t not in out:
                        out.append(t)
            if len(out) >= cap:
                break
    return out


def character_dossier(book, cid, url, model, timeout=120):
    """LLM dossier (gender, voice description) for one cast member.
    Persisted to cast[cid]['description']/[gender']. Returns entry or None."""
    entry = (book.get("cast") or {}).get(cid)
    if not entry:
        return None
    total_ch = max((s["chapter"] for s in book.get("segments", [])), default=60)
    snips = "\n".join(f"(ch {c} of {total_ch}) {t}"
                      for c, t in dialogue_snippets(book, cid))
    ctx = "\n".join(narration_context(book, cid))
    prompt = _DOSSIER_PROMPT % {"cid": entry.get("name") or cid,
                                "snips": snips or "(none)",
                                "ctx": ctx or "(none)"}
    try:
        payload = {"model": model,
                   "messages": [{"role": "user", "content": prompt}],
                   "stream": False, "think": False,
                   "options": {"temperature": 0.2, "num_predict": 512}}
        req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
        content = ((data.get("message") or {}).get("content") or "").strip()
        if content.startswith("```"):
            content = re.sub(r"^```[a-zA-Z]*\s*", "", content)
            content = re.sub(r"\s*```\s*$", "", content).strip()
        dossier = json.loads(content)
        if isinstance(dossier, dict) and dossier.get("description"):
            entry["description"] = dossier["description"].strip()
            entry["gender"] = dossier.get("gender") or "ambiguous"
            return entry
        return None
    except Exception as e:
        print(f"[dossier] {cid}: {e}", file=sys.stderr)
        return None


def apply_lexicon(book, text):
    """Replace terms that have an approved pronunciation respelling with the
    respelling so the TTS engine says them right (e.g. Panem -> PAN-em).
    Word-boundary replace, case-insensitive on the term (proper nouns)."""
    if not book or not text:
        return text
    approved = [(t, v.get("pron")) for t, v in (book.get("lexicon") or {}).items()
                if v.get("approved") and v.get("pron")]
    if not approved:
        return text
    for term, pron in approved:
        text = re.sub(rf"\b{re.escape(term)}\b", pron, text, flags=re.IGNORECASE)
    return text
