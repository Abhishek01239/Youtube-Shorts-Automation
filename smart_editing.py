"""
Smart editing helpers for Shorts:

  transcribe_for_short()  one Whisper pass on the raw clip; words are re-timed to
                          the Short's timeline so captions reuse them (no 2nd pass)
  score_clip()            AI clip picker: Groq rates how watchable a clip is (1-10)
  find_hype_moments()     loudest spikes (screams, explosions, kills) for punch-ins
  zoom_expressions()      ffmpeg expressions for a quick zoom + shake at those moments
  detect_facecam()        finds a streamer facecam so the Short can use a split layout

Every helper fails open: on any error it returns a neutral value and the pipeline
carries on exactly as before.
"""
import base64
import logging
import os
import subprocess
import tempfile

import numpy as np

import config

# Bundled (OpenCV 5 no longer ships this file in cv2.data). MIT-style Intel licence
# is in the file header.
_MODELS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "models")
_FACE_MODEL = os.path.join(_MODELS, "haarcascade_frontalface_default.xml")
# YuNet: works on OpenCV 4.5.4+ and 5.x (5.1 headless has no CascadeClassifier,
# which is why facecam detection silently never ran in GitHub Actions).
# Stored base64-encoded so the model can live in the repo as text.
_YUNET_MODEL = os.path.join(_MODELS, "face_detection_yunet_2023mar.onnx")
_YUNET_B64 = _YUNET_MODEL + ".b64"


def _decode_b64_model(b64_path, dest):
    """Decode a base64 model file to dest; returns dest or None."""
    try:
        with open(b64_path, "r", encoding="ascii") as fh:
            data = base64.b64decode(fh.read(), validate=False)
        with open(dest, "wb") as fh:
            fh.write(data)
        return dest
    except Exception as e:
        logging.info(f"[smart] Could not decode YuNet model: {e}")
        return None


def _yunet_path():
    """Path to the YuNet ONNX model, decoding the bundled base64 copy if needed."""
    if os.path.exists(_YUNET_MODEL):
        return _YUNET_MODEL
    if not os.path.exists(_YUNET_B64):
        return None
    dest = os.path.join(tempfile.gettempdir(), "face_detection_yunet_2023mar.onnx")
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        return dest
    return _decode_b64_model(_YUNET_B64, dest)


def _make_face_detector(cv2, W, H):
    """
    Returns detect(frame_bgr) -> [(cx, cy, w), ...], or None if no detector
    works in this OpenCV build. YuNet first (works on 5.x), Haar fallback.
    """
    if hasattr(cv2, "FaceDetectorYN"):
        model = _yunet_path()
        if model:
            try:
                yn = cv2.FaceDetectorYN.create(model, "", (W, H), 0.75, 0.3, 50)
                yn.setInputSize((W, H))

                def detect_yn(frame):
                    _, faces = yn.detect(frame)
                    if faces is None:
                        return []
                    return [(float(f[0] + f[2] / 2), float(f[1] + f[3] / 2), float(f[2]))
                            for f in faces if W * 0.02 <= f[2] <= W * 0.3]
                return detect_yn
            except Exception as e:
                logging.info(f"[smart] YuNet unavailable ({e}); trying Haar cascade.")
    if hasattr(cv2, "CascadeClassifier"):
        cascade = cv2.CascadeClassifier(_FACE_MODEL)
        if not cascade.empty():
            def detect_haar(frame):
                gray = cv2.equalizeHist(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
                out = []

                def scan(img, ox, oy, scale):
                    faces = cascade.detectMultiScale(
                        img, scaleFactor=1.05, minNeighbors=4,
                        minSize=(max(20, int(img.shape[1] * 0.04)),) * 2,
                        maxSize=(int(img.shape[1] * 0.6),) * 2,
                    )
                    out.extend((ox + (x + w / 2) / scale, oy + (y + h / 2) / scale, w / scale)
                               for (x, y, w, h) in faces)

                scan(gray, 0, 0, 1.0)
                qw, qh = W // 2, H // 2
                for ox, oy in ((0, 0), (qw, 0), (0, qh), (qw, qh)):
                    quad = cv2.resize(gray[oy:oy + qh, ox:ox + qw], None, fx=2, fy=2,
                                      interpolation=cv2.INTER_LINEAR)
                    scan(quad, ox, oy, 2.0)
                return out
            return detect_haar
    return None

# Must match the speed-up applied in video_processor.process_video().
SPEED = 1.2


def short_window(start, end):
    """(start, raw_duration) that process_video() cuts for a Short."""
    return start, min(max(end - start, 15.0), 45.0)


# ----------------------------------------------------------------------------
# Transcript (shared by the AI picker and the captions)
# ----------------------------------------------------------------------------
def transcribe_for_short(video_path, start, raw_dur, language=None):
    """
    Returns (words_on_short_timeline, plain_text). Words are (start, end, text)
    tuples, already shifted and sped up to match the processed Short.
    Returns (None, "") if transcription fails, so captions transcribe themselves.
    """
    try:
        from minecraft_captions import transcribe
        raw_words = transcribe(video_path, language)
    except Exception as e:
        logging.warning(f"[smart] Transcription failed, captions will retry on their own: {e}")
        return None, ""

    words = []
    for ws, we, text in raw_words:
        if ws < start or ws >= start + raw_dur:
            continue
        words.append(((ws - start) / SPEED, (min(we, start + raw_dur) - start) / SPEED, text))
    return words, " ".join(w[2] for w in words)


# ----------------------------------------------------------------------------
# AI clip picker
# ----------------------------------------------------------------------------
def analyze_clip(title, words=None, duration=None, game="", views=None, niche="gaming"):
    """
    One Groq call that (a) rates the clip 1-10 for the AI clip picker,
    (b) names the best self-contained 15-45 s segment from the timestamped
    transcript, and (c) classifies the moment (funny/clutch/rage/fail/insane)
    with its payoff timestamp and a hook line, for the moment finder/editor.
    Returns {"score", "reason", "window", "moment_type", "peak", "hook"};
    missing fields are None if unavailable.
    """
    result = {"score": None, "reason": "scoring failed", "window": None,
              "moment_type": None, "peak": None, "hook": None}
    if not config.GROQ_API_KEY:
        result["reason"] = "GROQ_API_KEY missing"
        return result
    try:
        from groq import Groq
        from metadata_generator import _available_chat_models, _extract_json
        from moment_finder import timestamped_transcript

        transcript = timestamped_transcript(words or []) or "(no speech: gameplay audio only)"
        length = f"{duration:.0f} seconds" if duration else "unknown length"
        prompt = f"""You pick and trim Twitch clips for a YouTube Shorts channel about "{niche}".

IMPORTANT CONTEXT:
- You only get the streamer's SPEECH (with timestamps in seconds). Viewers also SEE
  the gameplay and the streamer's face, so never mark a clip down for "no visible
  gameplay/action": you simply can't see it.
- Almost every Twitch clip is casual streamer talk, reactions and swearing. Judge
  this clip against OTHER TWITCH CLIPS, not against edited videos. A typical clip
  is a 5. Profanity alone is not a reason for a low score.
- Twitch views show how many real viewers already found it worth watching:
  thousands of views is a strong positive signal.
- Clips with no speech are common (pure gameplay); judge those on title and views.

Clip title: "{title}"
Game: {game or "unknown"}
Twitch views: {views if views is not None else "unknown"}
Clip length: {length}
Streamer speech, timestamped:
{transcript}

TASK 1 - score 1-10:
7-10: clear reaction, hype, funny line, rage, clutch, or a title that promises a payoff.
4-6: ordinary clip, nothing wrong with it.
1-3 ONLY for: an ad/sponsor read, pure dead air or menus with a dull title, speech
entirely in a language other than English with nothing to follow, or content unsafe
for a general audience (slurs, sexual content).

TASK 2 - best segment: pick the 15-45 second stretch a viewer would watch to the end.
It should open with a hook or quick setup (not a long build-up, no dead air), contain
the payoff (the reaction, punchline, play), and end 1-3 s after the payoff. The moment
people clipped is often near the END of a Twitch clip. Use null if you can't tell
(e.g. no speech).

TASK 3 - moment type: classify the payoff as exactly one of:
"funny" (joke, laugh, absurd), "clutch" (skilled play, comeback, win), "rage"
(anger, tilt, rant), "fail" (death, mistake, embarrassment), "insane"
(shocking/spectacular, fits none above). Give the payoff timestamp (peak) and
a hook of at most 5 words a viewer would see first (e.g. "WAIT FOR IT").

Reply with JSON only:
{{"score": <1-10>, "reason": "<one short sentence>", "start": <seconds or null>, "end": <seconds or null>, "moment_type": "<funny|clutch|rage|fail|insane or null>", "peak": <seconds or null>, "hook": "<max 5 words or null>"}}"""

        client = Groq(api_key=config.GROQ_API_KEY)
        for model in _available_chat_models(client)[:3]:
            try:
                resp = client.chat.completions.create(
                    messages=[{"role": "user", "content": prompt}],
                    model=model, temperature=0.2,
                )
                obj = _extract_json(resp.choices[0].message.content)
                if not obj or "score" not in obj:
                    continue
                result["score"] = max(1, min(10, int(round(float(obj["score"])))))
                result["reason"] = str(obj.get("reason", ""))[:200]
                try:
                    st, en = obj.get("start"), obj.get("end")
                    if st is not None and en is not None and float(en) > float(st):
                        result["window"] = (float(st), float(en))
                except (TypeError, ValueError):
                    pass
                mtype = str(obj.get("moment_type") or "").strip().lower()
                if mtype in ("funny", "clutch", "rage", "fail", "insane"):
                    result["moment_type"] = mtype
                try:
                    if obj.get("peak") is not None:
                        result["peak"] = float(obj["peak"])
                except (TypeError, ValueError):
                    pass
                hook = str(obj.get("hook") or "").strip()
                if hook and hook.lower() != "null":
                    result["hook"] = " ".join(hook.split()[:5]).upper()
                return result
            except Exception as e:
                logging.info(f"[smart] Groq model {model} failed for clip analysis: {e}")
    except Exception as e:
        logging.warning(f"[smart] Clip analysis unavailable: {e}")
    return result


def score_clip(title, transcript, game="", views=None, niche="gaming"):
    """Backwards-compatible wrapper: (score, reason) from a plain transcript."""
    words = [(0.0, 0.0, w) for w in (transcript or "").split()]
    r = analyze_clip(title, words, None, game=game, views=views, niche=niche)
    return r["score"], r["reason"]


def transcribe_full(video_path, language=None):
    """All words of the raw clip as (start, end, text), or None on failure."""
    try:
        from minecraft_captions import transcribe
        return transcribe(video_path, language)
    except Exception as e:
        logging.warning(f"[smart] Transcription failed, captions will retry on their own: {e}")
        return None


def words_for_short(raw_words, start, raw_dur):
    """Re-time raw-clip words onto the processed Short's (sped-up) timeline."""
    if raw_words is None:
        return None
    return [((ws - start) / SPEED, (min(we, start + raw_dur) - start) / SPEED, t)
            for ws, we, t in raw_words if start <= ws < start + raw_dur]


# ----------------------------------------------------------------------------
# Zoom punch-ins
# ----------------------------------------------------------------------------
def find_hype_moments(video_path, start, raw_dur, max_peaks=4, min_gap=2.5):
    """
    Finds the loudest sudden spikes in the clip's audio.
    Returns times (seconds) on the Short's sped-up timeline.
    """
    try:
        sr = 8000
        raw = subprocess.run(
            [config.get_ffmpeg_path(), "-v", "error", "-ss", str(start), "-t", str(raw_dur),
             "-i", video_path, "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"],
            capture_output=True, timeout=120, check=True,
        ).stdout
        audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        hop = int(sr * 0.05)  # 50 ms windows
        n = len(audio) // hop
        if n < 40:
            return []
        rms = np.sqrt(np.mean(audio[: n * hop].reshape(n, hop) ** 2, axis=1) + 1e-10)
        db = 20 * np.log10(rms)
        db = np.convolve(db, np.ones(3) / 3, mode="same")

        median, p95 = np.median(db), np.percentile(db, 95)
        if p95 - median < 6 or p95 < -45:   # flat/quiet audio: nothing stands out
            return []
        threshold = max(median + 8, p95 - 1.5)
        # "Sudden" = louder than the preceding ~1s by a clear margin
        prev = np.array([db[max(0, i - 20):i].mean() if i else db[0] for i in range(n)])
        cands = [i for i in range(1, n - 1)
                 if db[i] >= threshold and db[i] >= db[i - 1] and db[i] >= db[i + 1]
                 and db[i] - prev[i] >= 5]
        cands.sort(key=lambda i: db[i], reverse=True)

        dur_out = raw_dur / SPEED
        picked = []
        for i in cands:
            # Hit the zoom on the START of the sound, not its loudest point.
            j = i
            while j > 0 and i - j < 10 and db[j - 1] > prev[i] + 3:
                j -= 1
            t = j * 0.05 / SPEED
            if t < 0.4 or t > dur_out - 0.7:
                continue
            if all(abs(t - p) >= min_gap for p in picked):
                picked.append(t)
            if len(picked) >= max_peaks:
                break
        return sorted(round(p, 2) for p in picked)
    except Exception as e:
        logging.warning(f"[smart] Hype detection skipped: {e}")
        return []


def zoom_expressions(peaks, strength=0.14, shake_px=12):
    """
    ffmpeg expressions (scale w/h with eval=frame, crop x/y) giving a fast punch-in
    (60 ms attack, 550 ms ease-out) with a small shake at each peak, on a
    1080x1920 frame. Returns None when there are no peaks.
    """
    if not peaks:
        return None
    attack, length = 0.06, 0.55
    pulses = [
        f"between(t,{p:.2f},{p + length:.2f})*min((t-{p:.2f})/{attack},1)*(1-(t-{p:.2f})/{length})"
        for p in peaks
    ]
    P = "(" + "+".join(pulses) + ")"
    zoom = f"(1+{strength}*{P})"
    return {
        "w": f"trunc(1080*{zoom}/2)*2",
        "h": f"trunc(1920*{zoom}/2)*2",
        "x": f"(in_w-1080)/2+{shake_px}*sin(t*73)*{P}",
        "y": f"(in_h-1920)/2+{shake_px}*cos(t*61)*{P}",
    }


# ----------------------------------------------------------------------------
# Facecam detection
# ----------------------------------------------------------------------------
def _facecam_box(found, W, H, samples):
    """
    Pure grouping/box logic for detect_facecam: given face detections
    (cx, cy, w) across sampled frames, return the facecam crop box or None.
    A facecam is a small face that keeps turning up in roughly the same
    place; streamers lean and move, so the grouping tolerance is generous
    and 30% of samples is enough (the old 50% + tight tolerance missed
    real facecams entirely).
    """
    if not found:
        return None
    best = []
    for cx, cy, w in found:
        tol = max(w * 1.0, W * 0.04)
        group = [f for f in found if abs(f[0] - cx) < tol and abs(f[1] - cy) < tol]
        if len(group) > len(best):
            best = group
    if len(best) < max(3, samples * 0.3):
        return None
    cx = float(np.median([f[0] for f in best]))
    cy = float(np.median([f[1] for f in best]))
    fw = float(np.median([f[2] for f in best]))
    # A LARGE face in the middle is probably a gameplay character; a small
    # consistent face anywhere is a facecam (some sit bottom-centre).
    if fw > W * 0.18 and W * 0.3 < cx < W * 0.7 and H * 0.3 < cy < H * 0.7:
        return None

    aspect = 1080 / 640
    bw = min(fw * 4.2, W)
    bh = bw / aspect
    if bh > H:
        bh, bw = H, H * aspect
    x = int(min(max(cx - bw / 2, 0), W - bw))
    y = int(min(max(cy - bh * 0.45, 0), H - bh))
    return (x, y, int(bw) // 2 * 2, int(bh) // 2 * 2)


def detect_facecam(video_path, start, raw_dur, samples=16):
    """
    Looks for a streamer facecam: a small face that stays in the same spot across
    the clip. Returns a crop box (x, y, w, h) in source pixels sized for the
    1080x640 top panel of the split layout, or None.

    YuNet is the primary detector (OpenCV 5.1 in GitHub Actions has no
    CascadeClassifier); the Haar fallback also scans each corner quadrant
    upscaled 2x. Cross-sample consistency in _facecam_box rejects false
    positives.
    """
    try:
        import cv2
    except ImportError:
        return None
    try:
        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return None
        W = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        H = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        if W <= 0 or H <= 0 or W / H < 1.3:   # only for landscape sources
            cap.release()
            return None
        detect = _make_face_detector(cv2, W, H)
        if detect is None:
            cap.release()
            logging.warning("[smart] No face detector available in this OpenCV build; skipping facecam.")
            return None

        found = []
        for k in range(samples):
            t = start + raw_dur * (k + 0.5) / samples
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
            ok, frame = cap.read()
            if not ok:
                continue
            found += detect(frame)
        cap.release()

        box = _facecam_box(found, W, H, samples)
        if box:
            logging.info(f"[smart] Facecam found at {box} in {W}x{H} source")
        return box
    except Exception as e:
        logging.warning(f"[smart] Facecam detection skipped: {e}")
        return None
