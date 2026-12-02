"""
Moment finder v2: picks the best 15-45 s segment of a stream clip for a Short
and classifies *what kind* of moment it is (funny / clutch / rage / fail /
insane), so the editor can treat each kind differently.

Twitch clips are usually ~60 s and the moment people clipped is often at the
very end, so a fixed "middle 35 s" cut regularly loses it. This module:

  1. Builds per-0.5 s feature curves from the clip itself:
       audio   loudness vs the clip's own baseline, sudden rises, spectral
               flux (new sounds: shots, explosions, screams), a shout proxy
               (loud + bright spectrum) and a laughter proxy (3-7 Hz
               amplitude-modulation bursts in the vocal band)
       motion  frame-difference bursts, scene-cut spikes, and the
               "burst then sudden stillness" signature of a clutch/fail
       speech  talking rate + acceleration, and word-category hits for
               funny / clutch / rage / surprise / fail language, laughter
               tokens, shouting (ALL-CAPS / "!!"), pause-then-payoff gaps
  2. Combines features into typed curves (funny, clutch, rage, fail, insane)
     plus the classic overall excitement curve the RL bandit can re-weight.
  3. Scores every candidate window (15-45 s) on: average + peak excitement,
     novelty over the clip baseline, a strong first-2 s hook, no dead air,
     the peak landing at the position that suits its type (a clutch peaks
     late, a joke needs its laugh tail), a reaction tail after the peak,
     and a second-peak bonus for setup -> payoff structure.
  4. Cross-checks Groq's transcript pick (window + type + peak) and trusts
     it when the signals agree it is a strong window.
  5. Snaps both ends to sentence boundaries so speech is never cut mid-word,
     and returns edit hints (punch-in time/strength, slow-mo range, hook
     style) for the editor.

Everything fails open: a signal that can't be computed is left out, and if
nothing works the old middle cut is used. No new dependencies (numpy +
ffmpeg only).
"""
import logging
import re
import subprocess

import numpy as np

import config

STEP = 0.5            # seconds per feature sample
MIN_LEN, MAX_LEN = 15.0, 45.0
WINDOW_LENGTHS = (20.0, 25.0, 30.0, 35.0, 40.0, 45.0)
SPEED = 1.2           # must match video_processor's speed-up

# Where the peak should land inside the window, per moment type.
PEAK_TARGET = {"funny": 0.62, "clutch": 0.72, "rage": 0.60, "fail": 0.65, "insane": 0.68}
MOMENT_TYPES = tuple(PEAK_TARGET)

FUNNY_WORDS = {
    "lol", "lmao", "lmfao", "rofl", "haha", "hahaha", "hehe", "funny", "joke",
    "bruh", "bro", "dude", "dead", "dying", "crying", "silly", "stupid",
    "dumb", "goofy", "clown", "meme", "troll", "prank", "oops", "oopsie",
}
CLUTCH_WORDS = {
    "clutch", "ace", "1v1", "1v2", "1v3", "1v4", "1v5", "hp", "health",
    "noscope", "no", "scope", "flick", "headshot", "quad", "triple", "double",
    "kill", "kills", "killed", "win", "won", "last", "alive", "survive",
    "survived", "insane", "crazy", "unbelievable", "impossible", "godlike",
}
RAGE_WORDS = {
    "rage", "angry", "mad", "hate", "stupid", "idiot", "trash", "garbage",
    "worst", "unfair", "cheat", "cheater", "hacker", "lag", "lagging",
    "broken", "ridiculous", "annoying", "frustrated", "quit", "uninstall",
}
SURPRISE_WORDS = {
    "what", "wait", "wow", "omg", "god", "holy", "yo", "yooo", "oh", "no",
    "way", "how", "why", "wtf", "whoa", "damn", "jesus", "christ", "look",
}
FAIL_WORDS = {
    "fail", "failed", "died", "death", "dead", "fell", "fall", "missed",
    "miss", "oops", "oopsie", "rip", "gg", "lost", "lose", "losing", "wasted",
    "throw", "threw", "choke", "choked", "embarrassing", "awkward",
}
HYPE_WORDS = (
    FUNNY_WORDS | CLUTCH_WORDS | RAGE_WORDS | SURPRISE_WORDS | FAIL_WORDS |
    {"lets", "let's", "go", "yes", "run", "help", "nooo", "noooo", "come", "on"}
)
LAUGH = re.compile(r"\b(ha){2,}|\b(he){2,}|\blol\b|\blmao\b|\blmfao\b", re.I)


# ----------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------
def _normalise(x):
    """Scale to 0..1 using the clip's own 10th-95th percentile range."""
    if x is None or len(x) == 0:
        return None
    x = np.asarray(x, dtype=float)
    lo, hi = np.percentile(x, 10), np.percentile(x, 95)
    if hi - lo < 1e-6:
        return np.zeros_like(x)
    return np.clip((x - lo) / (hi - lo), 0, 1)


def _smooth(x, k=3):
    if x is None or len(x) == 0 or k <= 1:
        return x
    return np.convolve(x, np.ones(k) / k, mode="same")


def _pad(x, n):
    if x is None:
        return np.zeros(n)
    x = np.asarray(x, dtype=float)[:n]
    if len(x) < n:
        x = np.pad(x, (0, n - len(x)))
    return x


def _mix(parts):
    """Weighted average of (curve, weight) parts, skipping missing curves."""
    ok = [(c, w) for c, w in parts if c is not None and len(c)]
    if not ok:
        return None
    total = sum(w for _, w in ok)
    return sum(c * w for c, w in ok) / total


# ----------------------------------------------------------------------------
# Audio features
# ----------------------------------------------------------------------------
def _audio_features(video_path, n):
    sr = 16000
    raw = subprocess.run(
        [config.get_ffmpeg_path(), "-v", "error", "-i", video_path, "-vn",
         "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"],
        capture_output=True, timeout=180, check=True,
    ).stdout
    audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    hop = int(sr * STEP)
    m = min(n, len(audio) // hop)
    if m < 4:
        return None
    frames = audio[: m * hop].reshape(m, hop)
    rms = np.sqrt(np.mean(frames ** 2, axis=1) + 1e-10)
    db = 20 * np.log10(rms)
    level = _normalise(db - np.median(db))
    rise = _normalise(np.maximum(0, np.diff(db, prepend=db[0])))

    # Spectral flux + brightness (centroid) + vocal-band share per hop.
    win = np.hanning(hop)
    mags = np.abs(np.fft.rfft(frames * win, axis=1))
    freqs = np.fft.rfftfreq(hop, 1 / sr)
    flux = np.zeros(m)
    if m > 1:
        flux[1:] = np.maximum(0, np.diff(mags, axis=0)).sum(axis=1)
    flux = _normalise(flux)
    centroid = (mags * freqs).sum(axis=1) / (mags.sum(axis=1) + 1e-9)
    bright = _normalise(centroid)
    vocal = mags[:, (freqs >= 300) & (freqs <= 3000)].sum(axis=1)
    vocal_share = _normalise(vocal / (mags.sum(axis=1) + 1e-9))

    # Shout proxy: loud AND bright. Laughter proxy: the loudness envelope
    # pulses at 3-7 Hz (repeated "ha" bursts) while staying vocal.
    shout = _normalise(level * (0.5 + 0.5 * bright))
    laugh = _laugh_curve(audio, sr, m) * (0.4 + 0.6 * vocal_share)

    return {
        "level": _pad(level, n), "rise": _pad(rise, n), "flux": _pad(flux, n),
        "shout": _pad(shout, n), "laugh": _pad(_normalise(laugh), n),
        "audio": _pad(_mix([(level, 0.5), (rise, 0.2), (flux, 0.3)]), n),
    }


def _laugh_curve(audio, sr, m):
    """3-7 Hz modulation energy of the 50 ms loudness envelope, per STEP."""
    sub = int(sr * 0.05)
    k = len(audio) // sub
    if k < 40:
        return np.zeros(m)
    env = np.sqrt(np.mean(audio[: k * sub].reshape(k, sub) ** 2, axis=1) + 1e-10)
    env = env - np.convolve(env, np.ones(21) / 21, mode="same")   # detrend
    out = np.zeros(m)
    win = 40                                   # 2 s of envelope (20 Hz rate)
    for i in range(m):
        centre = int((i + 0.5) * STEP / 0.05)
        seg = env[max(0, centre - win // 2): centre + win // 2]
        if len(seg) < win // 2:
            continue
        spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg)))) ** 2
        mod_freqs = np.fft.rfftfreq(len(seg), 0.05)
        band = spec[(mod_freqs >= 3) & (mod_freqs <= 7)].sum()
        out[i] = band / (spec.sum() + 1e-12)
    return out


# ----------------------------------------------------------------------------
# Motion features
# ----------------------------------------------------------------------------
def _motion_features(video_path, n):
    """Frame-difference bursts, cut spikes and burst-then-stillness at 2 fps."""
    w, h = 64, 36
    raw = subprocess.run(
        [config.get_ffmpeg_path(), "-v", "error", "-i", video_path, "-an",
         "-vf", f"fps={1 / STEP},scale={w}:{h},format=gray", "-f", "rawvideo", "-"],
        capture_output=True, timeout=180, check=True,
    ).stdout
    frames = np.frombuffer(raw, dtype=np.uint8)
    m = min(n, len(frames) // (w * h))
    if m < 4:
        return None
    frames = frames[: m * w * h].reshape(m, h, w).astype(np.float32)
    diff = np.abs(np.diff(frames, axis=0, prepend=frames[:1])).mean(axis=(1, 2))
    burst = _smooth(_normalise(diff), 3)
    cut = _normalise(np.maximum(0, diff - np.percentile(diff, 90)))
    # Clutch/fail signature: strong motion, then the picture suddenly settles
    # (the play landed / the player died) while the reaction happens.
    still_after = np.zeros(m)
    for i in range(2, m - 1):
        before = burst[i - 2:i].mean()
        after = burst[i:i + 2].mean()
        still_after[i] = max(0.0, before - after) * before
    return {
        "motion": _pad(burst, n), "cut": _pad(_smooth(cut, 2), n),
        "still_after": _pad(_normalise(still_after), n),
    }


# ----------------------------------------------------------------------------
# Speech features
# ----------------------------------------------------------------------------
def _speech_features(words, n):
    if not words:
        return None
    cats = {"funny": FUNNY_WORDS, "clutch": CLUTCH_WORDS, "rage": RAGE_WORDS,
            "surprise": SURPRISE_WORDS, "fail": FAIL_WORDS}
    feats = {name: np.zeros(n) for name in list(cats) + ["rate", "hype", "laugh_text", "shout_text"]}
    pause_payoff = np.zeros(n)
    for k, (ws, we, text) in enumerate(words):
        i = int(ws / STEP)
        if i >= n:
            continue
        feats["rate"][i] += 1
        clean = re.sub(r"[^a-z0-9']", "", text.lower())
        for name, vocab in cats.items():
            if clean in vocab:
                feats[name][i] += 1
        if clean in HYPE_WORDS:
            feats["hype"][i] += 1
        if LAUGH.search(text):
            feats["laugh_text"][i] += 2
            feats["funny"][i] += 1
        if (text.isupper() and len(clean) > 1) or "!" in text:
            feats["shout_text"][i] += 1.5
        # A beat of silence, then a hype word: the classic payoff shape.
        if k > 0 and ws - words[k - 1][1] >= 0.5 and clean in HYPE_WORDS:
            pause_payoff[i] += 1
    out = {}
    for name, arr in feats.items():
        out[name] = _normalise(_smooth(arr, 4))
    out["accel"] = _normalise(np.maximum(0, np.diff(out["rate"], prepend=out["rate"][0])))
    out["pause_payoff"] = _normalise(_smooth(pause_payoff, 3))
    out["speech"] = _mix([(out["rate"], 0.3), (out["hype"], 0.45),
                          (out["accel"], 0.15), (out["pause_payoff"], 0.1)])
    return out


def classify_words(words):
    """Dominant moment type from transcript words alone (fallback signal)."""
    if not words:
        return None
    feats = _speech_features(words, max(1, int(words[-1][1] / STEP) + 2))
    if not feats:
        return None
    totals = {t: float(feats[t].sum()) for t in ("funny", "clutch", "rage", "fail")}
    totals["funny"] += float(feats["laugh_text"].sum())
    best = max(totals, key=totals.get)
    return best if totals[best] > 0 else None


# ----------------------------------------------------------------------------
# Typed curves
# ----------------------------------------------------------------------------
def _type_curves(f):
    """Combine raw features into one curve per moment type."""
    def g(name):
        return f.get(name)
    laugh = _mix([(g("laugh"), 0.55), (g("laugh_text"), 0.45)])
    curves = {
        "funny": _mix([(laugh, 0.45), (g("funny"), 0.35), (g("surprise"), 0.2)]),
        "clutch": _mix([(g("motion"), 0.3), (g("audio"), 0.25), (g("clutch"), 0.25),
                        (g("still_after"), 0.2)]),
        "rage": _mix([(g("shout"), 0.35), (g("rage"), 0.3), (g("shout_text"), 0.2),
                      (g("level"), 0.15)]),
        "fail": _mix([(g("still_after"), 0.3), (g("fail"), 0.3), (g("surprise"), 0.2),
                      (laugh, 0.2)]),
        "insane": _mix([(g("audio"), 0.35), (g("motion"), 0.3), (g("flux"), 0.2),
                        (g("surprise"), 0.15)]),
    }
    return {k: (_smooth(v, 3) if v is not None else None) for k, v in curves.items()}


def build_curves(video_path, duration, words=None, signal_weights=None):
    """All curves for a clip: base excitement + typed curves + raw features."""
    n = max(1, int(duration / STEP))
    w_audio, w_motion, w_speech = signal_weights or (0.45, 0.25, 0.30)
    feats = {}
    for name, fn in (("audio", lambda: _audio_features(video_path, n)),
                     ("motion", lambda: _motion_features(video_path, n)),
                     ("speech", lambda: _speech_features(words, n))):
        try:
            got = fn()
            if got:
                feats.update(got)
        except Exception as e:
            logging.info(f"[moment] {name} signal unavailable: {e}")
    if not feats:
        return None
    base = _mix([(feats.get("audio"), w_audio), (feats.get("motion"), w_motion),
                 (feats.get("speech"), w_speech)])
    if base is None:
        return None
    curves = {"base": _smooth(base, 3), "features": feats}
    curves.update(_type_curves(feats))
    return curves


def excitement_curve(video_path, duration, words=None, signal_weights=None):
    """Backwards-compatible: just the base 0..1 excitement curve."""
    curves = build_curves(video_path, duration, words, signal_weights)
    return curves["base"] if curves else None


# ----------------------------------------------------------------------------
# Window scoring
# ----------------------------------------------------------------------------
def _seg(curve, i, j):
    return curve[i:j] if curve is not None else None


def _type_score(curve, i, j, mtype):
    seg = _seg(curve, i, j)
    if seg is None or len(seg) == 0:
        return 0.0
    peak_idx = int(np.argmax(seg))
    peak_pos = peak_idx / max(1, len(seg) - 1)
    top = np.sort(seg)[-max(1, len(seg) // 5):].mean()
    score = 0.45 * seg.mean() + 0.55 * top
    score += 0.25 * max(0.0, 1 - abs(peak_pos - PEAK_TARGET[mtype]) / 0.35)
    # Reaction tail: something must still be happening right after the peak.
    tail = seg[peak_idx + 1: peak_idx + 1 + int(3 / STEP)]
    if len(tail):
        score += 0.15 * float(tail.mean())
    return float(score)


def score_window(curves, s, e):
    """Score one candidate window. Returns (score, moment_type, details)."""
    base = curves["base"]
    i, j = int(s / STEP), max(int(s / STEP) + 1, int(e / STEP))
    seg = base[i:j]
    if len(seg) == 0:
        return -1.0, "insane", {}
    peak_idx = int(np.argmax(seg))
    peak_pos = peak_idx / max(1, len(seg) - 1)
    top = np.sort(seg)[-max(1, len(seg) // 5):].mean()
    score = seg.mean() + 0.6 * seg.max() + 0.25 * top

    # Novelty: the peak must stand out from the whole clip, not just itself.
    novelty = float(seg.max() - np.median(base))
    score += 0.35 * novelty

    # Hook: the first 2 s decide whether anyone stays.
    hook = float(seg[: int(2 / STEP)].mean())
    score += 0.3 * hook
    if hook < 0.12:
        score -= 0.12

    # Dead air anywhere in the window is retention poison.
    dead = float((seg < 0.08).mean())
    score -= 0.35 * dead

    # Reaction tail after the peak, and don't cut while still rising.
    tail = seg[peak_idx + 1: peak_idx + 1 + int(3 / STEP)]
    if len(tail) == 0:
        score -= 0.18
    else:
        score += 0.2 * float(tail.mean())
    if peak_idx == len(seg) - 1:
        score -= 0.1

    # Second peak (setup -> payoff) separated from the main one.
    masked = seg.copy()
    lo, hi = max(0, peak_idx - int(4 / STEP)), min(len(seg), peak_idx + int(4 / STEP))
    masked[lo:hi] = 0
    if len(masked) and masked.max() > 0.65 * seg.max():
        score += 0.08

    # Typed score: what kind of moment is this window?
    type_scores = {t: _type_score(curves.get(t), i, j, t) for t in MOMENT_TYPES}
    mtype = max(type_scores, key=type_scores.get)
    score += 0.4 * type_scores[mtype]
    # Peak position suits the type.
    score += 0.15 * max(0.0, 1 - abs(peak_pos - PEAK_TARGET[mtype]) / 0.35)

    # Mild length preference: 25-40 s usually holds a full story.
    length = e - s
    score += 0.05 if 25 <= length <= 40 else 0.0
    details = {"peak_pos": round(peak_pos, 2), "novelty": round(novelty, 3),
               "hook": round(hook, 3), "dead_air": round(dead, 3),
               "type_scores": {k: round(v, 3) for k, v in type_scores.items()}}
    return float(score), mtype, details


def best_window(curves, duration, lengths=None):
    """Best (score, start, end, type, details) over all candidate windows."""
    best = (-1.0, 0.0, min(duration, 35.0), "insane", {})
    candidates = [l for l in (lengths or ()) if l <= duration] or WINDOW_LENGTHS
    for length in candidates:
        if length > duration:
            continue
        s = 0.0
        while s + length <= duration + 1e-6:
            sc, mtype, details = score_window(curves, s, s + length)
            if sc > best[0]:
                best = (sc, s, s + length, mtype, details)
            s += STEP
    return best


def best_signal_window(curve, duration, lengths=None):
    """Backwards-compatible wrapper on a bare excitement curve."""
    return best_window({"base": curve}, duration, lengths)[:3]


def _snap(words, start, end, duration):
    """Move cuts to pauses between sentences: start on a word that follows a gap,
    end just after a word (plus a short reaction tail)."""
    if not words:
        return start, end
    starts = [ws for k, (ws, we, t) in enumerate(words)
              if start - 2.5 <= ws <= start + 0.5 and (k == 0 or ws - words[k - 1][1] >= 0.35)]
    if starts:
        start = max(0.0, min(starts, key=lambda x: abs(x - start)) - 0.25)
    else:
        inside = [w for w in words if w[0] < start < w[1]]
        if inside:
            start = max(0.0, inside[0][0] - 0.25)
    running = [w for w in words if w[0] < end <= w[1] + 0.3]
    if running:
        end = running[-1][1]
    later = [w for w in words if end < w[0] <= end + 2.0]
    for k, w in enumerate(later):
        nxt = later[k + 1][0] if k + 1 < len(later) else None
        if nxt is None or nxt - w[1] >= 0.35:
            end = w[1]
            break
    end = min(duration, end + 0.6)
    if end - start > MAX_LEN:
        end = start + MAX_LEN
    if end - start < MIN_LEN:
        end = min(duration, start + MIN_LEN)
        start = max(0.0, end - MIN_LEN)
    return round(start, 2), round(end, 2)


def _edit_hints(mtype, start, peak):
    """How the editor should treat this moment (times on the raw timeline)."""
    hints = {"moment_type": mtype, "punch_in_at": peak, "punch_strength": 0.14,
             "slowmo": None, "freeze_at": None, "hook_style": "wait-for-it"}
    if peak is None:
        return hints
    if mtype in ("clutch", "insane"):
        hints["punch_strength"] = 0.2
        hints["slowmo"] = (round(max(start, peak - 0.4), 2), round(peak + 0.8, 2))
        hints["hook_style"] = "watch-this"
    elif mtype == "funny":
        hints["punch_strength"] = 0.12
        hints["hook_style"] = "wait-for-the-end"
    elif mtype == "rage":
        hints["punch_strength"] = 0.17
        hints["hook_style"] = "he-lost-it"
    elif mtype == "fail":
        hints["freeze_at"] = peak
        hints["hook_style"] = "wait-for-it"
    return hints


# ----------------------------------------------------------------------------
# Main entry point
# ----------------------------------------------------------------------------
def find_best_moment(video_path, duration, words=None, ai_window=None,
                     signal_weights=None, lengths=None, ai_type=None, ai_peak=None):
    """
    Returns {"start", "end", "method", "peak", "moment_type", "confidence",
    "edit_hints"} for the best 15-45 s segment.
    ai_window / ai_type / ai_peak: optional Groq pick from the transcript.
    signal_weights / lengths: optional RL-bandit choices (see rl/bandit.py).
    """
    fallback_len = min(duration, 35.0)
    fallback = {"start": round((duration - fallback_len) / 2, 2),
                "end": round((duration + fallback_len) / 2, 2), "method": "middle",
                "peak": None, "moment_type": classify_words(words) or "insane",
                "confidence": 0.0, "edit_hints": _edit_hints("insane", 0.0, None)}
    if duration <= 0:
        return fallback
    if duration <= 22:
        mtype = ai_type or classify_words(words) or "insane"
        return {"start": 0.0, "end": round(duration, 2), "method": "whole clip",
                "peak": ai_peak, "moment_type": mtype, "confidence": 0.5,
                "edit_hints": _edit_hints(mtype, 0.0, ai_peak)}

    curves = build_curves(video_path, duration, words, signal_weights)
    if curves is None:
        return fallback
    sig_score, s, e, mtype, details = best_window(curves, duration, lengths)
    method = "signals"

    if ai_window:
        a_s, a_e = max(0.0, float(ai_window[0])), min(duration, float(ai_window[1]))
        lo, hi = MIN_LEN - 3, MAX_LEN + 3
        if lengths:
            lo, hi = max(lo, min(lengths) - 5), min(hi, max(lengths) + 5)
        if lo <= a_e - a_s <= hi:
            a_e = min(a_e, a_s + MAX_LEN)
            ai_score, ai_mtype, _ = score_window(curves, a_s, max(a_e, a_s + MIN_LEN))
            # Trust the AI's story sense when signals agree it's strong, or
            # when both independently name the same kind of moment.
            agree = (ai_type or ai_mtype) == mtype
            if ai_score >= 0.72 * sig_score or (agree and ai_score >= 0.55 * sig_score):
                s, e, method = a_s, max(a_e, a_s + MIN_LEN), "AI + signals"
                mtype = ai_type or ai_mtype

    s, e = _snap(words, s, e, duration)
    # Peak inside the chosen window (AI's peak wins when it lands inside).
    base = curves["base"]
    i, j = int(s / STEP), max(int(s / STEP) + 1, int(e / STEP))
    peak = round((i + int(np.argmax(base[i:j]))) * STEP, 1)
    if ai_peak is not None and s <= float(ai_peak) <= e:
        peak = round(float(ai_peak), 1)
    confidence = float(np.clip(0.35 + 0.5 * details.get("novelty", 0)
                               + 0.3 * details.get("type_scores", {}).get(mtype, 0), 0, 1))
    return {"start": s, "end": e, "method": method, "peak": peak,
            "moment_type": mtype, "confidence": round(confidence, 2),
            "edit_hints": _edit_hints(mtype, s, peak)}


def timestamped_transcript(words, max_chars=2500):
    """'[12.4] text ...' lines, one per sentence-ish chunk, for the LLM."""
    if not words:
        return ""
    lines, cur, cur_start = [], [], None
    for k, (ws, we, t) in enumerate(words):
        if cur_start is None:
            cur_start = ws
        cur.append(t)
        gap = words[k + 1][0] - we if k + 1 < len(words) else 99
        if gap >= 0.6 or len(cur) >= 14 or t.endswith((".", "?", "!")):
            lines.append(f"[{cur_start:.1f}-{we:.1f}] {' '.join(cur)}")
            cur, cur_start = [], None
    out = "\n".join(lines)
    return out[:max_chars]
