"""TTS engine abstraction: narrate(text, instruct, profile) -> WAV bytes.

Providers are endpoints or engines, not baked-in code:
  - "ollama":    any OpenAI-compatible /v1/audio/speech server (lfm3 today).
  - "qwen3-tts": local Qwen3-TTS (qwen_tts package on MPS); preset speakers
                 + instruct, or VoiceDesign from a description.

A "voice profile" bundles everything chosen for one narrator:
    profiles_dir / *.json  =  {name, engine, model, voice, speaker,
                               chunk, instruct, seed, director_enabled}
Books reference a profile by name at render time.
"""
import io
import json
import os
import sys
import urllib.request
from pathlib import Path

import tts_settings

PROFILES_DIR = Path(__file__).resolve().parent.parent / "settings" / "voice_profiles"  # repo root


def list_voice_profiles():
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    out = {}
    for p in sorted(PROFILES_DIR.glob("*.json")):
        try:
            out[p.stem] = json.loads(p.read_text())
        except Exception:
            pass
    return out


def get_voice_profile(slug):
    p = PROFILES_DIR / f"{slug}.json"
    if p.is_file():
        try:
            return json.loads(p.read_text())
        except Exception:
            pass
    return None


def ephemeral_voice_profile(engine, **fields):
    """Build an in-memory profile dict for previewing without saving."""
    defaults = {"qwen3-tts": {}, "ollama": {"model": "lfm3-audio"},
                "phonon": {"model": "phonon:40m-en"}}
    prof = dict(defaults.get(engine, {}))
    prof.update({k: v for k, v in fields.items() if v is not None})
    prof["engine"] = engine
    if engine == "qwen3-tts":
        model = ("Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice" if fields.get("qwen_speaker")
                 else "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign")
        prof["qwen_model"] = model
        prof["model"] = model
    return prof


def save_voice_profile(slug, data):
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    if data.get("engine") == "qwen3-tts":
        # CustomVoice model serves preset speakers; VoiceDesign serves instruct-only
        model = ("Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice" if data.get("qwen_speaker")
                 else "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign")
        data["qwen_model"] = model
        data["model"] = model
    (PROFILES_DIR / f"{slug}.json").write_text(json.dumps(data, indent=2))
    return data


def delete_voice_profile(slug):
    p = PROFILES_DIR / f"{slug}.json"
    if p.is_file():
        p.unlink()


_model_cache = {}


def _seed_rng(seed):
    if seed is not None:
        import torch
        torch.manual_seed(seed)


def _ollama_speech(text, profile):
    s = tts_settings.get()
    payload = {"model": profile.get("model") or s["model"],
               "voice": profile.get("voice") or s["voice"],
               "input": text}
    if profile.get("instruct"):
        payload["input"] = f"[{profile['instruct']}] {text}"
    req = urllib.request.Request(
        profile.get("tts_url") or s["tts_url"],
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=240) as resp:
        return resp.read()


QWEN_VENV_PY = Path(__file__).resolve().parent.parent / "qwen_tts_venv/bin/python"
QWEN_WORKER = Path(__file__).resolve().parent / "qwen_worker.py"


def _resolve_qwen_device(want):
    """auto: mps on Apple Silicon/macOS, cuda when a CUDA torch build is
    present in the worker venv, else cpu."""
    if want and want != "auto":
        return want
    if sys.platform == "darwin" and os.uname().machine == "arm64":
        return "mps"
    try:
        import subprocess
        probe = subprocess.run(
            [str(QWEN_VENV_PY), "-c",
             "import torch; print(torch.cuda.is_available())"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            timeout=30)
        if probe.returncode == 0 and probe.stdout.strip() == "True":
            return "cuda"
    except Exception:
        pass
    return "cpu"


def _qwen_synthesize(text, profile, instruct_override=None):
    """Qwen3-TTS runs in its own venv (torch deps live there): subprocess worker."""
    import subprocess
    import tempfile
    speaker = profile.get("qwen_speaker")
    payload = {
        "text": text,
        "model": (profile.get("qwen_model") if profile.get("qwen_model")
                  else ("Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice" if speaker
                        else "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign")),
        "device": _resolve_qwen_device(profile.get("qwen_device", "auto")),
        "speaker": speaker,
        "language": profile.get("qwen_language", "Auto"),
        "instruct": instruct_override or profile.get("instruct") or "",
        "seed": profile.get("seed"),
        "temperature": profile.get("temperature"),
        "top_k": profile.get("top_k"),
        "top_p": profile.get("top_p"),
        "repetition_penalty": profile.get("repetition_penalty"),
        "max_new_tokens": profile.get("max_new_tokens"),
    }
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        out_path = tf.name
    result = subprocess.run(
        [str(QWEN_VENV_PY), str(QWEN_WORKER),
         json.dumps(payload), out_path],
        capture_output=True, text=True, timeout=600)
    if result.returncode != 0:
        raise RuntimeError(f"qwen worker failed: {result.stderr[-400:]}")
    return Path(out_path).read_bytes()


def _qwen_generate(text, profile):
    return _qwen_synthesize(text, profile)


def _qwen_design(text, profile, instruct_override=None):
    return _qwen_synthesize(text, profile, instruct_override)


def narrate(text, instruct="", profile_slug=None, seed=None, profile=None):
    """Render one segment under a voice profile.

    profile_slug: which voice profile; falls back to global default settings.
    instruct:     per-segment emotion ("tense", "sad", ...) from the director
                  or a free-text description; engines that don't support it
                  ignore it.
    seed:         pin sampling for designed voices (Qwen3-TTS).
    profile:      ephemeral profile dict (preview without saving); overrides
                  profile_slug when given.
    """
    s = tts_settings.get()
    prof = profile if profile is not None else (
        get_voice_profile(profile_slug) if profile_slug else None)
    profile = prof
    if profile is None:
        # fall back to the user's default voice profile before raw defaults
        profile = get_voice_profile(s.get("default_voice_profile") or "")
    if profile is None:
        profile = {"engine": s["engine"]}
    engine = profile.get("engine", s["engine"])
    combined_instruct = " ".join(
        x for x in (profile.get("instruct") or "", instruct) if x).strip()

    if engine == "qwen3-tts":
        # designed (instruct-only, no preset speaker) vs custom-voice
        use_seed = seed if seed is not None else profile.get("seed")
        if use_seed is not None:
            profile = dict(profile, seed=use_seed)
        if not profile.get("qwen_speaker"):
            return _qwen_design(text, profile, combined_instruct or None)
        return _qwen_generate(text, profile) if not instruct else \
            _qwen_design(text, profile, combined_instruct)
    if engine == "ollama" or engine == "phonon":
        return _ollama_speech(text, profile)
