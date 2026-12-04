"""Qwen3-TTS subprocess worker: args = <json payload> <out.wav>"""
import json
import sys

import torch
import soundfile as sf
from qwen_tts import Qwen3TTSModel

payload = json.loads(sys.argv[1])
out = sys.argv[2]

if payload.get("seed") is not None:
    torch.manual_seed(int(payload["seed"]))

dev = payload.get("device", "mps")
model_id = payload["model"]
sp = payload.get("speaker")

try:
    model = Qwen3TTSModel.from_pretrained(model_id, device_map=dev,
                                          dtype=torch.bfloat16)
except (ValueError, RuntimeError, ImportError) as e:
    # requested device not available on this machine (e.g. mps off-mac,
    # cuda without a GPU): fall back to cpu rather than crash.
    print(f"[qwen_worker] device '{dev}' unavailable ({e}); retrying on cpu",
          file=sys.stderr)
    dev = "cpu"
    model = Qwen3TTSModel.from_pretrained(model_id, device_map=dev,
                                          dtype=torch.float32)
# generation overrides: only pass what the user actually set so the model's
# generate_config.json defaults apply for everything else.
gen_kwargs = {}
for key in ("temperature", "top_k", "top_p", "repetition_penalty",
            "max_new_tokens"):
    if payload.get(key) is not None:
        gen_kwargs[key] = payload[key]

lang = payload.get("language") or "Auto"

if sp:
    wavs, sr = model.generate_custom_voice(
        text=payload["text"], language=lang, speaker=sp,
        instruct=payload.get("instruct") or "", **gen_kwargs)
else:
    wavs, sr = model.generate_voice_design(
        text=payload["text"], language=lang,
        instruct=payload.get("instruct") or "", **gen_kwargs)
sf.write(out, wavs[0], sr)
