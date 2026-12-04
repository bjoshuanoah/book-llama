"""Per-segment voiced rendering plan builder.

build_voiced_parts(book, ch_n, text) -> [(text, speaker_cid|None, pause_ms), ...]

Takes a chapter's flat text plus the scan's per-segment attribution and
returns render parts in reading order (each part is a 3-tuple (text,
speaker_cid|None, pause_after_ms)):
  - narration segments            -> (text, None)   [narrator voice]
  - attributed dialogue segments  -> (quote_part, cid) and
                                     (tag_part, None)
    where the attribution tag after the closing quote ("Kruger asked...")
    is split off and given to the narrator, per split_voiced_tail.

The caller then merges consecutive same-voice parts into <=maxc chunks so the
TTS engine gets natural-length pieces instead of per-sentence stutters.
"""
import re


def _norm(s):
    """Loose text key: collapse whitespace/quotes for alignment matching."""
    return re.sub(r'[\s“”"‘’]+', '', (s or "")).lower()


def build_voiced_parts(book, ch_n, text):
    segs = [s for s in book.get("segments", []) if s["chapter"] == ch_n]
    if not segs:
        return [(text, None, 0)]
    # Loose-align each segment to the flat text so narration/quote boundaries
    # follow the scan exactly.
    key = _norm(text)
    pos, out = 0, []
    for s in segs:
        body = _norm(s.get("text"))
        if not body:
            continue
        idx = key.find(body, pos)
        if idx < 0:
            # fall back: search anywhere (hash drift after prep edits)
            idx = key.find(body)
        if idx < 0:
            continue
        raw = s.get("text") or ""
        start = pos if idx >= pos else idx
        # emit any skipped narration gap first
        if idx > pos:
            gap = text[pos:start]
            if gap.strip():
                out.append((gap.strip(), None, 0))
        speaker = (s.get("speaker") or None) if not s.get("uncertain") else None
        if speaker:
            head, tail = _quote_tail_split(raw)
            out.append((head, speaker, 0))
            if tail:
                out.append((tail, None, 0))
        else:
            out.append((raw.strip(), None, 0))
        pos = start + len(body)
    tail = text[pos:]
    if tail.strip():
        out.append((tail.strip(), None, 0))
    return out


def _quote_tail_split(raw):
    """'What tribes are here?" Kruger asked, ...' -> (quote, tag)."""
    from bookcast import split_voiced_tail
    return split_voiced_tail(raw)


def merge_parts(parts, maxc):
    """Merge consecutive parts with the same voice into <=maxc pieces.
    Part shape: (text, speaker). Never merges across different speakers."""
    out = []
    cur_text, cur_spk, cur_pause = "", None, 0
    for part in parts:
        text, spk = part[0], part[1]
        pause = part[2] if len(part) > 2 else 0
        if spk != cur_spk and cur_text:
            out.append((cur_text, cur_spk, cur_pause))
            cur_text, cur_spk, cur_pause = "", None, 0
        cur_pause = max(cur_pause, pause)
        for w in re.split(r'(\s+)', text):
            if not w.strip():
                cur_text += w if cur_text else w.strip()
                continue
            if len(cur_text) + 1 + len(w) > maxc and cur_text.strip():
                out.append((cur_text.strip(), cur_spk, cur_pause))
                cur_text = w
                cur_spk = spk
            else:
                cur_text = (cur_text + " " + w).strip() if cur_text else w
                cur_spk = spk
    if cur_text.strip():
        out.append((cur_text.strip(), cur_spk, cur_pause))
    return out
