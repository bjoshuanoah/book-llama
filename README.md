<div align="center">

# 🦙 Book Llama

<img src="static/podcast-cover.jpg" alt="Book Llama podcast cover" width="420">

**Turn your EPUBs into narrated audiobooks — locally, with per-character voices.**

Drop an EPUB in, get a chaptered `book.m4b` with cover art and a full cast,
then listen in the podcast app you already use.

`macOS (Apple Silicon · Intel) · Linux · Windows (wsl) · Ollama · Qwen3-TTS`

</div>

---

## What it does

| | |
|---|---|
| 📥 | **Drop an EPUB** — chapters are split, text is cleaned (page numbers, headers, HTML residue) automatically |
| 🔍 | **Character scan** — a local LLM labels every sentence: narrator, speaker, or uncertain; a merge pass consolidates labels into a real cast with aliases |
| 🎭 | **Cast & voices** — assign saved voice profiles or design fresh voices from a text prompt (Qwen3-TTS voice design, seed-pinned) |
| ✅ | **Text review** — one-click attribution with context evidence, split multi-quote lines, per-character gender corrections |
| 🎧 | **Render** — voiced quote spans + narrator tags per chapter → concatenated MP3 → chaptered M4B with cover art |
| 📡 | **Podcast feeds** — each household listener gets a private feed URL for their shelf |
| 🔄 | **Stale-audio invalidation** — change a voice, edit text, or adjust spacing and only the affected chapters re-render |

## Quick start

Works on **macOS (Apple Silicon & Intel), Linux, and Windows via the bash script below** (Windows: run the same commands in WSL, or follow the manual steps).

```bash
git clone https://github.com/bjoshuanoah/book-llama.git
cd book-llama
./install.sh
.venv/bin/python server/serve.py --port 8000
```

Open **http://localhost:8000/create**, drop an EPUB, drop your mic. 🎙️

`install.sh` is a one-shot setup: it installs **Ollama** (brew), pulls the three models
(`lfm3-audio` for speech, `phonon:40m-en` for a second engine, `ornith-1.5:9b` as the
director LLM), creates the server venv from `requirements.txt`, and optionally sets up
the **Qwen3-TTS voice-design venv** (say yes when prompted — it's a ~2 GB torch install,
weights stream on first use). On Linux with an NVIDIA GPU the worker
auto-uses CUDA; anywhere else it falls back to CPU (slower but works).

### Manual setup

<details>
<summary>Step by step</summary>

```bash
# 1. Ollama + models
brew install ollama && ollama serve &
ollama pull lfm3-audio && ollama pull phonon:40m-en && ollama pull ornith-1.5:9b

# 2. Server venv
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 3. (Optional) Qwen3-TTS for designed voices
python3 -m venv qwen_tts_venv
qwen_tts_venv/bin/pip install qwen-tts torch torchaudio soundfile

# 4. Run
.venv/bin/python server/serve.py --port 8000
```

</details>

> **Engine choice is automatic**: the TTS-model list only offers Qwen3-TTS if its
> venv is installed and importable — otherwise you see only Ollama-backed engines.

## How the pipeline works

```
EPUB ──▶ split_chapters ──▶ textprep (auto-fix) ──▶ character scan (director LLM)
                                                            │
                                            cast merge (aliases, duplicates)│
                                                            ▼
                 book.json (segments · cast · lexicon · chapters)
                                                            │
                 voiced plan (quote spans / narrator tags)  ▼
                                            │
                                     render (TTS per chunk)
                                            ▼
                              chapter.mp3 ──▶ book.mp3 ──▶ book.m4b
                                                            ▼
                                            podcast feed per listener
```

- `book.json` is the per-book store: segments (id, hash, speaker, emotion), cast,
  lexicon, per-chapter audio ledger.
- Attribution is **positional**: the LLM labels segments by index/order and the count
  must match — model text drift can't corrupt prose.
- Context windows: each attribution call sees 40 labeled sentences plus 6 before/6
  after as read-only context.
- Near-duplicate speakers fold automatically (Claudius Templesmith / Claudius
  Tempustus → one character), with unmatched labels reported honestly.

## Project layout

```
├── install.sh              # one-shot setup
├── requirements.txt        # server deps
├── core/                   # pipeline
│   ├── prep.py, split_chapters.py      EPUB ingest
│   ├── build_orchestrator.py           build flow driver
│   ├── textprep.py                     findings + fixes
│   ├── render.py, render_m4b.py        synthesis + assembly
│   ├── voiced_plan.py                  quote/narrator voice spans
├── server/                 # HTTP app
│   ├── serve.py                        routes, feeds, static, watcher
│   ├── bookcast.py                     book.json store (cast, scan, review)
│   ├── director.py, pending_preview.py
│   ├── ui.html                         the SPA
├── tts/                    # synthesis engines
│   ├── tts_engine.py                   engine dispatch + qwen worker spawn
│   ├── tts_settings.py, voices.py
│   ├── qwen_worker.py                  subprocess worker (optional venv)
├── static/                 # app icons, feed artwork, socket.io client
└── test_bookcast.py
```

## Cast attribution, honestly

The scan's LLM is a **labeler, not a rewriter**: it receives numbered sentences and
must return one label per index (`NARRATION`, `SPEAKER:<name>`, `UNSURE:<name>`), with
count and order integrity checked. Prose can't be corrupted by model drift. When it
can't attribute confidently, the line lands in **Text Review** with:

- **context evidence** — the surrounding lines with their confident speakers,
  and one-click "attribute → Name" from a confident neighbor,
- a **speaker picker** ordered by dialogue frequency,
- a **split composer** that pre-slices multi-quote lines at quote boundaries for
  per-piece attribution.

## Data & privacy

Everything runs on your machine. The repo contains no secrets, no books, and no
server state:

| Path | Role | In repo? |
|---|---|---|
| `library/` | your books, audio, covers | ❌ |
| `settings/` | runtime settings, voices, listeners | ❌ |
| `keys/` (→ `settings/keys`) | Adobe DRM key material | ❌ never |
| `qwen_tts_venv/` | optional torch venv | ❌ |
| `.venv/` | server venv | ❌ |

Feed URLs are LAN-only (`http://<your-ip>:8000/feed/<listener>.xml`).

## CLI extras

- `python redeem_acsm.py book.acsm --outdir library/Inbox` — redeem a Libby/Adobe loan
  into a DRM-free EPUB (LibbyDL/DeDRM tooling lives in the `private-tools` folder next
  to the repo; not bundled).

## License

MIT — see [LICENSE](LICENSE).
