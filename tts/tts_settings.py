"""Per-instance TTS settings shared by render.py and the web UI.

One render pipeline: voice + model live here (.settings.json), not per
profile. render.py reads these values at call time via tts_settings.get(),
so a UI edit takes effect on the next book render without restarts.
"""
import json
from pathlib import Path

SETTINGS_DIR = Path(__file__).resolve().parent.parent / "settings"  # repo root
SETTINGS_FILE = SETTINGS_DIR / "settings.json"

DEFAULTS = {
    "default_voice_profile": "",
    "voice": "male-american-english",
    "model": "lfm3-audio",
    "chunk": 1500,
    # --- provider abstraction -------------------------------------------
    # tts engine: "ollama" (OpenAI-compat /v1/audio/speech on speech_* url)
    #             "qwen3-tts" (local qwen_tts package, MPS)
    "engine": "ollama",
    "tts_url": "http://127.0.0.1:11434/v1/audio/speech",
    # voice-director LLM (emotion extraction) — any chat endpoint
    "director_url": "http://127.0.0.1:11434/api/chat",
    "director_model": "ornith-1.5:9b",
    "director_enabled": True,
    # qwen engine options
    "qwen_speaker": "Aiden",
    # device for the Qwen3-TTS worker: auto-picks mps on Apple Silicon,
    # cpu elsewhere (override in settings.json, e.g. "cuda" with CUDA torch)
    "qwen_device": "auto",
    "qwen_dtype": "bfloat16",
    # tts model registry: slug -> {name, engine, model, tts_url}
    "tts_models": {
        "lfm3": {"name": "lfm3 (Ollama)", "engine": "ollama",
                  "model": "lfm3-audio", "tts_url": "http://127.0.0.1:11434/v1/audio/speech"},
        "phonon": {"name": "Phonon 40M EN (Ollama)", "engine": "phonon",
                    "model": "phonon:40m-en", "tts_url": "http://127.0.0.1:11434/v1/audio/speech"},
        "qwen3-tts": {"name": "Qwen3-TTS (local)", "engine": "qwen3-tts",
                       "model": "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice", "tts_url": ""},
    },
    # designed voices: slug -> {instruct, seed} (VoiceDesign model)
}


# Voices accepted by Ollama's /v1/audio/speech (verified against the server
# error-message list): gender optionally followed by a language tag.
VOICES = [
    f"{g}-{lang}"
    for g in ("female", "male")
    for lang in (
        "american-english", "arabic", "british-english", "chinese", "danish",
        "dutch", "english", "finnish", "french", "german", "greek", "hebrew",
        "italian", "japanese", "korean", "polish", "portuguese", "spanish",
        "swedish", "turkish",
    )
]


def get():
    """Effective settings: DEFAULTS overlaid with .settings.json (if valid)."""
    merged = dict(DEFAULTS)
    if SETTINGS_FILE.is_file():
        try:
            data = json.loads(SETTINGS_FILE.read_text())
            for key in DEFAULTS:
                if key in data and data[key] not in (None, ""):
                    merged[key] = data[key]
        except Exception:
            pass
    return merged


def update(**changes):
    """Persist partial changes; returns the full effective settings."""
    merged = get()
    for key in DEFAULTS:
        if key in changes and changes[key] not in (None, ""):
            merged[key] = changes[key]
    SETTINGS_FILE.write_text(json.dumps(merged, indent=2))
    return merged


if __name__ == "__main__":
    print(json.dumps(get(), indent=2))
