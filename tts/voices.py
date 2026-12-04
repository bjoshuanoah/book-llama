"""Designed voices: create a voice from a seed + natural-language description.

VoiceDesign renders aren't deterministic across runs unless the model's
generation seed is pinned. A designed voice is stored as:
    voices.json:  slug -> {"instruct": str, "seed": int, "name": str}

The seed is passed into model.generate kwargs (transformers seeding of a
torch.Generator on the mps device). Re-rendering the same book with the
same voice uses the same instruct+seed for consistency across chapters.
"""
import json
import random
from pathlib import Path

VOICES_FILE = Path(__file__).resolve().parent.parent / "settings" / "voices.json"  # repo root

DESIGN_TEST_TEXT = ("Chapter one. If you can hear this, the voice is ready "
                    "to read.")


def load():
    if VOICES_FILE.is_file():
        try:
            return json.loads(VOICES_FILE.read_text())
        except Exception:
            return {}
    return {}


def save(voices):
    VOICES_FILE.write_text(json.dumps(voices, indent=2))


def create(instruct, seed=None, name=None):
    voices = load()
    slug = name or f"voice-{len(voices) + 1}"
    slug = slug.lower().replace(" ", "-")
    seed = int(seed) if seed is not None else random.randint(0, 2**31 - 1)
    voices[slug] = {"instruct": instruct, "seed": seed, "name": name or slug}
    save(voices)
    return voices[slug], slug


def get(slug):
    return load().get(slug)
