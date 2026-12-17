"""Roblox story Shorts: write story -> voice it -> animate -> upload.

Used by pipeline.py for channels whose source_type is "roblox_story".
"""
import json
import logging
import os
import shutil
import traceback
from datetime import datetime, timedelta, timezone

import config
from roblox_story import voices
from roblox_story.render import render_video
from roblox_story.writer import write_story

HISTORY_NAME = "story_history.json"


def _history_path():
    return os.path.join(config.get_channel_dir(), HISTORY_NAME)


def _load_history():
    try:
        with open(_history_path(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def _save_history(items):
    with open(_history_path(), "w", encoding="utf-8") as f:
        json.dump(items[-200:], f, indent=2, ensure_ascii=False)


def make_story_short(out_dir, history=None, min_words=240, max_words=340):
    """Write and render one story. Returns (video_path, story, duration)."""
    history = history or []
    story = write_story(
        recent_premises=[h.get("premise") for h in history if h.get("premise")],
        recent_names=[n for h in history for n in h.get("names", [])],
        min_words=min_words, max_words=max_words,
    )
    cast = voices.cast_voices(story["characters"])
    sr = voices.sample_rate()
    line_audio = {}
    for si, scene in enumerate(story["scenes"]):
        for li, line in enumerate(scene["lines"]):
            spk, scale = cast.get(line["speaker"], cast["Narrator"])
            line_audio[(si, li)] = voices.synthesize(line["text"], spk, scale)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    work = os.path.join(out_dir, f"story_{stamp}")
    os.makedirs(work, exist_ok=True)
    with open(os.path.join(work, "story.json"), "w", encoding="utf-8") as f:
        json.dump(story, f, indent=2, ensure_ascii=False)
    video_path = os.path.join(out_dir, f"story_{stamp}.mp4")
    _, duration = render_video(story, line_audio, sr, video_path, work, ffmpeg=config.get_ffmpeg_path() or "ffmpeg")
    logging.info(f"[+] Rendered story Short ({duration:.0f}s): {video_path}")
    return video_path, story, duration


def story_metadata(story):
    tags = story.get("tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",")]
    tags = [t for t in tags if t][:15] or ["roblox", "roblox story", "roblox animation"]
    hashtags = story.get("hashtags") or ["#roblox", "#robloxstory", "#shorts"]
    hashtags = [h if h.startswith("#") else f"#{h}" for h in hashtags][:5]
    desc = (story.get("description") or story.get("concept") or "").strip()
    desc += "\n\nA new Roblox story every day. Subscribe so you don't miss the next one!"
    return {"title": story["title"][:90], "description": desc, "tags": tags, "hashtags": hashtags}


def run_roblox_story_pipeline(channel, upload_fn, token_info=None, token_path=None, default_gap=2):
    """Generate `shorts_per_run` story Shorts and upload/schedule them."""
    name = channel["channel_name"]
    count = int(channel.get("shorts_per_run", 1))
    gap = channel.get("upload_schedule", {}).get("interval_hours", default_gap)
    words = channel.get("story_words", [240, 340])
    out_dir = config.get_processed_dir()
    history = _load_history()
    uploads, errors = [], []
    now = datetime.now(timezone.utc)

    for i in range(count):
        try:
            video_path, story, duration = make_story_short(out_dir, history, words[0], words[1])
            meta = story_metadata(story)
            # First Short goes public right away, the rest are spaced by the channel interval.
            publish_at = None if i == 0 else now + timedelta(hours=i * gap)
            if channel.get("dry_run"):
                video_id = None
                logging.info(f"[dry_run] Not uploading {video_path}")
            else:
                video_id = upload_fn(video_path, meta, schedule_time=publish_at,
                                     token_info=token_info, token_path=token_path)
                uploads.append({"video_id": video_id, "title": meta["title"],
                                "publish_time": (publish_at or now).strftime("%Y-%m-%dT%H:%M:%S.000Z")})
            history.append({"date": now.strftime("%Y-%m-%d"), "title": story["title"],
                            "premise": story.get("premise_summary") or story.get("concept"),
                            "names": [c["name"] for c in story["characters"]],
                            "words": story.get("word_count"), "seconds": round(duration),
                            "video_id": video_id})
            _save_history(history)
            if not channel.get("keep_files") and video_id:
                os.remove(video_path)
                shutil.rmtree(video_path[:-4], ignore_errors=True)
        except Exception as e:
            logging.error(f"[!] Story Short {i + 1}/{count} for {name} failed: {e}")
            traceback.print_exc()
            errors.append(str(e))

    made = len(uploads) if not channel.get("dry_run") else count - len(errors)
    status = "Success" if made == count else "Partial Success" if made else "Failed"
    return {"channel_name": name, "shorts_created": made, "videos_created": 0,
            "uploads": uploads, "status": status, "error": "; ".join(errors) or None}
