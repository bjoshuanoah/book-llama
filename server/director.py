"""Voice direction: split narrative text into emotion-tagged segments.

Uses a local LLM (default: Ollama) as the voice director. The provider is
whatever endpoint settings.director_url points at — Ollama's /api/chat
today, any OpenAI-compatible /v1/chat/completions server later.

The invariant that matters: the segment texts, when re-joined, reproduce
the passage exactly. The director is not allowed to rewrite prose.
"""
import json
import re
import urllib.request

EMOTION_VOCAB = [
    "calm", "tense", "angry", "fearful", "sad", "sadness", "urgent",
    "weary", "sarcastic", "tender", "excited", "relieved", "determined",
    "shocked", "neutral", "love", "joy", "nervous", "panic", "hopeful",
    "curious", "guilty", "protective", "defiant", "anxious",
]

SYSTEM_PROMPT = (
    "You are a voice director for an audiobook. Split the PASSAGE into "
    "segments of 1-3 sentences preserving every word in order with "
    "nothing added or removed, but collapse each segment's whitespace runs to single spaces. For each segment choose one dominant emotion, "
    "such as: " + ", ".join(EMOTION_VOCAB) + ". Output strictly one line per "
    "segment in the format: [emotion] segment text. No numbering, no "
    "commentary, no markdown."
)


def _chat(url, payload, timeout=180):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def direct_segment(text, url="http://127.0.0.1:11434/api/chat",
                   model="ornith-1.5:9b"):
    """Return [{emotion, text}] for the passage, or None on failure."""
    payload = {
        "model": model,
        "messages": [
            {"role": "user",
             "content": SYSTEM_PROMPT + "\n\nPASSAGE:\n" + text},
        ],
        "stream": False,
        "keep_alive": 0,
        "options": {"temperature": 0},
    }
    # Model sampling is nondeterministic on long passages; a drifted run
    # (dropped word) fails the integrity gate, so retry once before giving
    # up. Gate stays strict: never render a rewritten book.
    for attempt in range(2):
        try:
            data = _chat(url, payload)
        except Exception:
            return None
        plan = _parse_segments(
            data.get("message", {}).get("content", ""), text)
        if plan is not None:
            return plan
    return None


def _parse_segments(content, text):
    """Parse director lines into [{emotion, text}] or None.

    Integrity gate: every word of the passage must survive re-segmentation
    (quote/punctuation normalization OK). The model folds newline runs to
    single spaces, so keys are whitespace- and punctuation-stripped.
    """
    segments = []
    for line in content.strip().splitlines():
        m = re.match(r"^(?:\[([a-z-]+)\]|([a-z-]+):?)\s*(.+)$",
                     line.strip(), re.IGNORECASE)
        if m:
            emotion = (m.group(1) or m.group(2) or "").lower()
            seg_text = m.group(3).strip()
            if seg_text and emotion:
                segments.append({"emotion": emotion, "text": seg_text})
    if not segments:
        return None
    key_orig = _norm_key(re.sub(r"\s+", " ", text.strip()).strip())
    rejoined = _norm_key(" ".join(s["text"] for s in segments))
    if rejoined != key_orig:
        return None
    return segments


def _norm_key(s):
    """Loose prose key: lowercase, drop spaces/punctuation for integrity check.
    The director may normalize quotes/dashes while re-segmenting; prose words
    are what must survive."""
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def ollama_unload(model, base="http://127.0.0.1:11434"):
    """Free a director model from memory (same trick as the TTS unload)."""
    try:
        req = urllib.request.Request(
            base + "/api/generate",
            data=json.dumps({"model": model, "keep_alive": 0}).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=30).read()
    except Exception:
        pass
