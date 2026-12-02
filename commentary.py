#!/usr/bin/env python3
"""
commentary.py
Adds an original English commentary voiceover to a processed Short.

Why: a short spoken hook in the first 2 seconds makes a reposted clip
transformative, builds channel identity, and gives the captions something
original to sync to. The clip audio is ducked under the voice, never removed.

Pipeline slot (pipeline.py step 4b, per-channel "commentary": true):
    processed 9:16 Short -> commentary voiceover -> auto captions -> upload

Fails open by design: any error raises, and the caller keeps the original
audio and speech captions.

Script generation uses Groq when GROQ_API_KEY is set, with a template
fallback so the step still works offline. Speech uses the local Piper TTS
in piper_utils.py (en_US voice, no extra API key).
"""
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from config import GROQ_API_KEY

WORDS_PER_SECOND = 2.4  # energetic Shorts narration pace


def _run(cmd):
    return subprocess.run(cmd, check=True, capture_output=True, text=True)


def _probe_duration(path):
    out = _run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "json", str(path),
    ]).stdout
    return float(json.loads(out)["format"]["duration"])


def _has_audio(path):
    out = _run([
        "ffprobe", "-v", "error", "-select_streams", "a",
        "-show_entries", "stream=index", "-of", "json", str(path),
    ]).stdout
    return bool(json.loads(out).get("streams"))


def _clean_script(text):
    text = re.sub(r"\s+", " ", text or "").strip().strip('"')
    # Keep only speakable characters; Piper reads punctuation as pauses.
    text = re.sub(r"[^A-Za-z0-9 ,.!?'\-]", "", text)
    return text.strip()


def _fallback_script(title, transcript, max_words):
    title = _clean_script(re.sub(r"#\w+", "", title or ""))
    hook = "Watch what happens next."
    body = _clean_script(transcript)[:200]
    script = f"{hook} {title}. {body}".strip()
    return " ".join(script.split()[:max_words])


def generate_script(title, transcript, niche, duration):
    """Short English commentary script sized to the clip length."""
    max_words = max(12, min(90, int((duration or 30) * WORDS_PER_SECOND)))
    if GROQ_API_KEY:
        try:
            from groq import Groq
            client = Groq(api_key=GROQ_API_KEY)
            prompt = (
                "Write an energetic English voiceover script for a YouTube Short.\n"
                f"Niche: {niche}\nClip title: {title}\n"
                f"Clip speech transcript: {(transcript or '')[:600]}\n"
                f"Rules: at most {max_words} words. First sentence is a hook that "
                "creates curiosity in under 2 seconds. Narrate what is happening "
                "like a story with rising tension and a payoff at the end. "
                "Plain spoken English only, no hashtags, no emojis, no stage "
                "directions. Return only the script text."
            )
            resp = client.chat.completions.create(
                messages=[{"role": "user", "content": prompt}],
                model="llama-3.3-70b-versatile",
                temperature=0.8,
            )
            script = _clean_script(resp.choices[0].message.content)
            if len(script.split()) >= 8:
                return " ".join(script.split()[:max_words])
        except Exception as e:
            print(f"[commentary] Groq script failed ({e}); using fallback script.")
    return _fallback_script(title, transcript, max_words)


def _word_timings(script, voice_duration):
    """Distribute words over the voice track, weighted by word length."""
    words = script.split()
    if not words or voice_duration <= 0:
        return []
    weights = [max(2, len(w)) for w in words]
    total = sum(weights)
    timings, t = [], 0.0
    for w, weight in zip(words, weights):
        span = voice_duration * weight / total
        timings.append((round(t, 3), round(t + span, 3), w))
        t += span
    return timings


def add_commentary(input_path, output_path, title="", transcript="",
                   niche="gaming", duration=None):
    """Mix an English voiceover over ducked clip audio.

    Returns (output_path, word_timings) where word_timings is a list of
    (start, end, word) tuples for the caption step. Raises on failure so
    the caller can fail open.
    """
    from piper_utils import synthesize_piper

    input_path, output_path = Path(input_path), Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if duration is None:
        duration = _probe_duration(input_path)

    script = generate_script(title, transcript, niche, duration)
    if not script:
        raise RuntimeError("commentary script is empty")

    with tempfile.TemporaryDirectory() as tmp:
        voice_path = os.path.join(tmp, "voice.wav")
        synthesize_piper(script, voice_path)
        voice_duration = _probe_duration(voice_path)

        if _has_audio(input_path):
            audio_filter = (
                "[0:a]volume=0.25[bg];[1:a]volume=1.0[vo];"
                "[bg][vo]amix=inputs=2:duration=first:dropout_transition=0[a]"
            )
        else:
            audio_filter = "[1:a]volume=1.0[a]"

        _run([
            "ffmpeg", "-y", "-i", str(input_path), "-i", voice_path,
            "-filter_complex", audio_filter,
            "-map", "0:v", "-map", "[a]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
            "-shortest", str(output_path),
        ])

    if not output_path.exists() or output_path.stat().st_size < 1000:
        raise RuntimeError("commentary mix produced no output")
    return str(output_path), _word_timings(script, voice_duration)
