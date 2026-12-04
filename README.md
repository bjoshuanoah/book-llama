# Book Llama

Turn your EPUBs into narrated audiobooks locally, and listen right in the podcast app you already use.

Book Llama is a local studio: drop an EPUB into `library/Inbox/`, get a fully assembled `book.m4b` with real chapter markers, cover art, and per-character voices — narrated by local TTS models running on Ollama or Qwen3-TTS (Apple Silicon/mps). It also publishes each listener's shelf as a private podcast feed over your LAN.

## Pipeline

1. **Prepare** — the EPUB is split into per-chapter text files + `manifest.json` (sentence-level segments for speaker attribution).
2. **Text review** — safe mechanical fixes (page numbers, repeated headers, HTML residue, entities) are applied automatically. Director-class findings (ALL-CAPS prose, entities the deterministic pass can't safely fix) are surfaced for one-click review.
3. **Character scan** — a local LLM (the "director") labels every segment as narration, a speaker, or uncertain; a second merge pass consolidates raw speaker tokens into real characters, with alias folding.
4. **Casting** — assign saved voice profiles or design custom voices per character (seed pinned for reproducibility; full Qwen3-TTS sampling controls exposed).
5. **Render** — per-chapter MP3 with voiced quote spans and narrator tags, assembled into `book.mp3`, converted to chaptered `book.m4b` with cover.
6. **Feeds** — per-listener private podcast feeds (`http://<lan-ip>:8000/feed/<listener>.xml`).
7. **Stale-audio invalidation** — voice/text/spacing changes mark affected chapters; the next render rebuilds only those.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python serve.py --port 8000
```

Open `http://localhost:8000/create`, drop an EPUB, configure Settings.

### Optional: Qwen3-TTS (voice design)

The Qwen engine runs in an isolated venv with torch (MPS recommended):

```bash
python3 -m venv qwen_tts_venv
qwen_tts_venv/bin/pip install qwen-tts torch torchaudio soundfile
```

`qwen_worker.py` is spawned automatically per synthesis; model weights download on first use. Configure the engine in Studio settings.

### Optional: Libby / Adobe DRM redemption

`LibbyDL/` is vendored DeDRM tooling; `redeem_acsm.py` redeems a Libby `.acsm` loan into a DRM-free EPUB (standalone CLI, not wired into the server):

```bash
python redeem_acsm.py /path/to/book.acsm --outdir library/Inbox
```

Adobe key material lives in `./keys/` (gitignored; created by the DeDRM tooling after an anonymous Adobe ID activation) and is **never** committed.

## Directory map

| Path | What it is | Committed |
|---|---|---|
| `*.py`, `ui.html`, `static/` | Application code + assets | yes |
| `library/` | Your books: audio, covers, chapter text | **no** |
| `settings/` | Runtime settings, listener profiles, voice profiles | **no** |
| `keys/` (→ `settings/keys`) | Adobe DRM key material | **no** |
| `.venv/`, `qwen_tts_venv/` | Python environments | **no** |
| `node_modules/` | Local test tooling only | **no** |

## Secrets

No secrets are hard-coded; everything runtime-specific (TTS endpoints, model names, director model) lives in `settings/settings.json` and defaults are generated on first run. Adobe DRM keys stay in `keys/` (gitignored). A CI-time secret scan is recommended before publishing anything beyond this repo.
