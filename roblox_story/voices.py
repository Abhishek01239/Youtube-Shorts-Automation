"""Gives every character its own free Piper voice (one multi-speaker model).

Speaker ids were picked from en_US-libritts_r-medium by measured pitch, so
male / female / kid characters sound different from each other.
"""
import io
import random
import wave
from pathlib import Path

import numpy as np
import requests

VOICE_NAME = "en_US-libritts_r-medium"
VOICE_BASE = ("https://huggingface.co/rhasspy/piper-voices/resolve/main/"
              "en/en_US/libritts_r/medium/")
VOICES_DIR = Path(__file__).resolve().parent.parent / "data" / "piper_voices"

NARRATOR_SPEAKER = 90
MALE = [36, 594, 342, 135, 288, 738, 720, 522, 27, 531, 297, 432, 666, 855, 459, 882, 369, 891, 225, 801]
FEMALE = [324, 873, 0, 126, 639, 387, 810, 657, 153, 756, 279, 63, 252, 234, 468, 45, 864, 567, 144, 99]
KID = [162, 396, 837, 675, 207, 558, 702, 18, 315, 693, 54, 603, 351, 576, 108, 306, 9, 513]

SAMPLE_RATE = 22050
_voice = None


def _ensure_model():
    VOICES_DIR.mkdir(parents=True, exist_ok=True)
    model = VOICES_DIR / f"{VOICE_NAME}.onnx"
    for path in (model, VOICES_DIR / f"{VOICE_NAME}.onnx.json"):
        if path.exists() and path.stat().st_size > 1000:
            continue
        print(f"[*] Downloading Piper voice file {path.name}...")
        with requests.get(VOICE_BASE + path.name, stream=True, timeout=300) as r:
            r.raise_for_status()
            tmp = path.with_suffix(path.suffix + ".part")
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    f.write(chunk)
            tmp.rename(path)
    return model


def _load():
    global _voice, SAMPLE_RATE
    if _voice is None:
        try:
            from piper_tts import PiperVoice
        except ImportError:
            from piper import PiperVoice
        _voice = PiperVoice.load(str(_ensure_model()))
        SAMPLE_RATE = _voice.config.sample_rate
    return _voice


def cast_voices(characters, seed=None):
    """Map character name -> (speaker_id, length_scale). Narrator included."""
    rng = random.Random(seed)
    pools = {"male": rng.sample(MALE, len(MALE)), "female": rng.sample(FEMALE, len(FEMALE)),
             "kid": rng.sample(KID, len(KID))}
    cast = {"Narrator": (NARRATOR_SPEAKER, 1.02)}
    for c in characters:
        if c.get("age") == "kid":
            pool = pools["kid"]
        elif (c.get("gender") or "").lower().startswith("f"):
            pool = pools["female"]
        else:
            pool = pools["male"]
        # Small speed differences help the voices sound like different people.
        cast[c["name"]] = (pool.pop(0), rng.uniform(0.95, 1.05))
    return cast


def synthesize(text, speaker_id, length_scale=0.92):
    """Return mono float32 audio for one line."""
    try:
        from piper_tts import SynthesisConfig
    except ImportError:
        from piper import SynthesisConfig
    voice = _load()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        voice.synthesize_wav(text, w, syn_config=SynthesisConfig(
            speaker_id=speaker_id, length_scale=length_scale, noise_scale=0.667, noise_w_scale=0.8))
    buf.seek(0)
    with wave.open(buf) as w:
        audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
    # Trim leading/trailing silence so dialogue feels snappy.
    loud = np.where(np.abs(audio) > 0.01)[0]
    if len(loud):
        audio = audio[max(0, loud[0] - 400): loud[-1] + 1200]
    return audio


def sample_rate():
    _load()
    return SAMPLE_RATE
