import os
import sys
import time
import json
import argparse
import logging
from datetime import datetime, timezone, timedelta
import config
from twitch_finder import find_twitch_clips, mark_video_seen as mark_twitch_seen
from twitch_downloader import download_twitch_clip
from video_finder import find_videos, find_playlist_videos, mark_video_seen as mark_youtube_seen
from downloader import download_video
from audio_analyzer import analyze_audio
from highlight_detector import get_highlights, get_full_clip_range
from video_processor import process_video, process_compilation_video, get_video_duration, get_video_height
from minecraft_captions import add_captions
from quality_enhancer import enhance_video
from smart_editing import (short_window, analyze_clip, transcribe_full, words_for_short,
                           find_hype_moments, zoom_expressions, detect_facecam)
from moment_finder import find_best_moment
from metadata_generator import generate_metadata, generate_video_metadata
from youtube_uploader import (upload_short, upload_video, get_upload_count_today,
                              get_scheduled_count_for_day, log_upload as record_upload)
from facebook_uploader import upload_fb_video
from notifier import notify_report

# RL editing bandit (fails open: the pipeline runs normally without it)
try:
    from rl import bandit as rl_bandit
except Exception as e:
    rl_bandit = None

# Import the news pipeline for RSS processing (direct file load for GH-Actions context)
run_news_pipeline = None
try:
    import os, importlib.util
    current_dir = os.path.dirname(os.path.abspath(__file__))
    file_path = os.path.join(current_dir, "src", "news_pipeline.py")
    if not os.path.exists(file_path):
        file_path = os.path.join(current_dir, "news_pipeline.py")
    spec = importlib.util.spec_from_file_location("news_pipeline", file_path)
    news_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(news_mod)
    run_news_pipeline = getattr(news_mod, "run_news_pipeline", None)
except Exception as e:
    run_news_pipeline = None


logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

def cleanup_disk():
    """Cleans up temporary downloaded and processed video files to preserve storage."""
    logging.info("[*] Cleaning up temporary video files...")
    raw_dir = config.get_raw_videos_dir()
    processed_dir = config.get_processed_dir()
    for folder in [raw_dir, processed_dir]:
        if os.path.exists(folder):
            for filename in os.listdir(folder):
                if filename.startswith('.'): 
                    continue
                file_path = os.path.join(folder, filename)
                try:
                    if os.path.isfile(file_path):
                        os.unlink(file_path)
                except Exception as e:
                    logging.warning(f"Failed to delete {file_path}: {e}")

def run_channel_pipeline(channel, default_count=6, default_gap=2):
    channel_name = channel["channel_name"]
    niche = channel.get("niche", "gaming")
    # Destination platform: "youtube" (default) or "facebook".
    platform = (channel.get("platform") or "youtube").lower()
    channel_fb_cfg = channel.get("facebook")

    # Pause gate: if "paused_until": "YYYY-MM-DD" is set and today < that date,
    # skip this channel entirely (no sourcing, no uploads). Resumes automatically
    # on the date.
    paused_until = channel.get("paused_until")
    if paused_until:
        try:
            pause_date = datetime.strptime(paused_until, "%Y-%m-%d").date()
            if datetime.now(timezone.utc).date() < pause_date:
                logging.info(f"[!] Channel '{channel_name}' is paused until {paused_until}. Skipping.")
                return {
                    "channel_name": channel_name,
                    "shorts_created": 0,
                    "videos_created": 0,
                    "uploads": [],
                    "status": f"Paused until {paused_until}",
                    "error": None,
                }
            else:
                logging.info(f"[*] Channel '{channel_name}': pause window ({paused_until}) over — resuming.")
        except ValueError:
            logging.warning(f"[!] Invalid paused_until for '{channel_name}': {paused_until!r} (expected YYYY-MM-DD). Ignoring.")

    # Config-driven: shorts count from channels.json (e.g. 3 for ExistingChannel)
    # Videos-only channels get videos_per_run > 0; shorts-only get shorts_per_run > 0
    shorts_per_run = channel.get("shorts_per_run", 3)
    # Hard daily cap: never more than this many Shorts per channel per day.
    max_shorts_per_day = int(channel.get("max_shorts_per_day", config.MAX_SHORTS_PER_DAY))
    # Long-form video length target (seconds). Every long-form video is edited
    # to land between min_video_seconds (20 min) and max_video_seconds (40 min).
    min_video_seconds = channel.get("min_video_seconds", 1200)   # 20 minutes
    max_video_seconds = channel.get("max_video_seconds", 2400)  # 40 minutes
    # Keep the original clip audio with NO added background music.
    use_bgm = bool(channel.get("use_bgm", False))
    
    # Resolve schedule
    schedule_config = channel.get("upload_schedule", {})
    interval_hours = schedule_config.get("interval_hours", default_gap)
    
    # Set the active channel in config to isolate paths
    config.set_active_channel(channel_name)
    
    # 1. Handle credentials setup
    creds_config = channel.get("youtube_oauth_credentials")
    token_info = None
    token_path = None
    
    if isinstance(creds_config, dict):
        # Inline token content: Write it to the channel's dynamic token file path if not already present
        token_path = config.get_token_file()
        if not os.path.exists(token_path):
            parent_dir = os.path.dirname(os.path.abspath(token_path))
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            with open(token_path, "w", encoding="utf-8") as f:
                json.dump(creds_config, f, indent=4)
        token_info = creds_config
    elif isinstance(creds_config, str):
        # A filepath to the token
        token_path = creds_config
    else:
        # Fallback to default
        token_path = config.get_token_file()
        
    logging.info(f"\n==================================================")
    logging.info(f"[*] Starting Pipeline for Channel: {channel_name}")
    logging.info(f"Niche: {niche} | Shorts/run: {shorts_per_run} (max {max_shorts_per_day}/day, no long videos) | Interval: {interval_hours}h | BGM: {use_bgm}")
    logging.info(f"==================================================")
    
    # 2. Check upload quota today
    uploads_today = get_upload_count_today()
    logging.info(f"[*] Total uploads recorded today prior to run for '{channel_name}': {uploads_today}/{config.MAX_UPLOADS_PER_DAY}")
    if uploads_today >= config.MAX_UPLOADS_PER_DAY:
        logging.info(f"[!] Daily quota limit reached ({uploads_today}/{config.MAX_UPLOADS_PER_DAY}). Skipping upload phase.")
        return {
            "channel_name": channel_name,
            "shorts_created": 0,
            "videos_created": 0,
            "uploads": [],
            "status": "Skipped (Quota reached)",
            "error": None
        }
        
    # 2b. Daily Short cap (default 3): count what was already uploaded today
    # and only make the rest. A second run on the same day uploads nothing.
    remaining_today = max(0, max_shorts_per_day - uploads_today)
    if remaining_today <= 0:
        logging.info(f"[!] Daily Short cap reached ({uploads_today}/{max_shorts_per_day}). Nothing to upload today.")
        return {
            "channel_name": channel_name,
            "shorts_created": 0,
            "videos_created": 0,
            "uploads": [],
            "status": f"Skipped (daily cap of {max_shorts_per_day} Shorts reached)",
            "error": None
        }
    if shorts_per_run > remaining_today:
        logging.info(f"[*] Daily cap: {uploads_today} already today, so making {remaining_today} (not {shorts_per_run}).")
        shorts_per_run = remaining_today
    channel = {**channel, "shorts_per_run": shorts_per_run}

    # 3. Sourcing videos
    source_config = channel.get("source_configuration", {})
    source_type = source_config.get("source_type", "twitch").lower()
    target_games = source_config.get("target_games")
    
    # Handle RSS sources separately (news pipelines)
    if source_type == "rss":
        if run_news_pipeline is None:
            raise ValueError("RSS source_type requires news_pipeline module. Please check src/news_pipeline.py")
        
        logging.info(f"[*] Processing AINEWS channel '{channel_name}' via RSS pipeline")
        
        # Run the news pipeline for this channel
        news_result = run_news_pipeline(channel)
        
        return {
            "channel_name": channel_name,
            "shorts_created": news_result.get("shorts_created", 0),
            "videos_created": 0,  # News pipeline doesn't create long-form videos
            "uploads": news_result.get("uploads", []),
            "status": news_result.get("status", "Failed"),
            "error": news_result.get("error", None)
        }
    
    # 4. Sourcing videos (original logic for Twitch/YouTube)
    videos = []
    if source_type == "twitch":
        target_games = source_config.get("target_games")
        videos = find_twitch_clips(target_games=target_games)
    elif source_type == "youtube_search" or source_type == "youtube_api":
        query = source_config.get("query", niche)
        max_subs = source_config.get("max_subs", 100000)
        videos = find_videos(niche_query=query, max_subs=max_subs)
    elif source_type == "youtube_playlist":
        playlist_id = source_config.get("playlist_id")
        if playlist_id:
            videos = find_playlist_videos(playlist_id=playlist_id)
        else:
            raise ValueError(f"Playlist ID is missing in source_configuration for channel {channel_name}")
    else:
        raise ValueError(f"Unsupported source_type: {source_type}")
        
    if not videos:
        logging.warning(f"[-] No suitable unseen videos/clips found for channel {channel_name}.")
        return {
            "channel_name": channel_name,
            "shorts_created": 0,
            "videos_created": 0,
            "uploads": [],
            "status": "No candidate videos",
            "error": None
        }

    now_utc = datetime.now(timezone.utc)
    base_publish_time = now_utc + timedelta(hours=interval_hours)
    
    uploaded_count = 0
    ai_rejections = 0  # AI picker: lowers the bar as rejections pile up
    rl_on = bool(rl_bandit) and rl_bandit.is_enabled(channel)
    publish_slots = []   # [(datetime, "HH")] learned publish times, one per Short
    good_titles, bad_titles = [], []
    if rl_on:
        logging.info(f"[RL] Editing bandit active for '{channel_name}'.")
        try:
            # Try the clips from streamers / games that did best for us first.
            videos = rl_bandit.rank_candidates(channel_name, videos)
            # Publish at the hours that have brought the most views, never
            # more than the daily cap on any calendar day.
            publish_slots = rl_bandit.choose_slots(
                channel_name, channel, shorts_per_run, now=now_utc,
                day_has_room=lambda d, taken: get_scheduled_count_for_day(d) + taken < max_shorts_per_day,
            )
            good_titles, bad_titles = rl_bandit.title_examples(channel_name)
        except Exception as e:
            logging.warning(f"[RL] Planning step failed ({e}); using defaults.")
            publish_slots = []
    uploads_info = []
    upload_error = None
    abort_pipeline = False
    
    for video in videos:
        if uploaded_count >= shorts_per_run:
            logging.info(f"[+] Target run goal of {shorts_per_run} scheduled Shorts achieved for {channel_name}!")
            break
            
        logging.info(f"\n>>> Processing Candidate [{uploaded_count + 1}/{shorts_per_run}]: {video['title']} (ID: {video['video_id']})")
        time.sleep(2)
        
        # 1. Download Video
        video_path = None
        if source_type == "twitch":
            video_path = download_twitch_clip(video)
        else:
            video_path = download_video(video['video_id'])
            
        if not video_path or not os.path.exists(video_path):
            logging.error(f"[!] Downloading video failed for ID: {video['video_id']}")
            if source_type == "twitch":
                mark_twitch_seen(video['video_id'])
            else:
                mark_youtube_seen(video['video_id'])
            continue
            
        # 1b. Source quality gate: upscaled low-res clips look blurry on phones.
        min_height = channel.get("min_source_height", 480)
        src_height = get_video_height(video_path)
        if src_height and src_height < min_height:
            logging.info(f"[-] Source is only {src_height}p (< {min_height}p). Skipping low-quality clip.")
            if source_type == "twitch":
                mark_twitch_seen(video['video_id'])
            else:
                mark_youtube_seen(video['video_id'])
            cleanup_disk()
            continue

        # 2. Analyze Audio
        has_voice, is_silent = analyze_audio(video_path)
        mute_audio = False  # KEEP ORIGINAL AUDIO — NO MUTING, NO BGM (user request)
        if has_voice:
            logging.info("[+] Voice detected — keeping original audio (no mute)")
        elif is_silent:
            logging.info("[+] Silent — keeping original audio (no BGM added)")
        else:
            logging.info("[+] Original clip audio preserved — no BGM, no mute")
            
        # 3. Highlight Detection
        highlights = get_highlights(video_path, num_clips=1)
        if not highlights:
            logging.info("[-] No exciting highlights found.")
            if source_type == "twitch":
                mark_twitch_seen(video['video_id'])
            else:
                mark_youtube_seen(video['video_id'])
            cleanup_disk()
            continue
            
        scene = highlights[0]

        # 3b. One Whisper pass over the WHOLE raw clip: feeds the AI picker, the
        # moment finder and the captions.
        raw_words = transcribe_full(video_path)
        clip_len = get_video_duration(video_path)

        # 3c. One Groq call: clip score (AI picker) + its pick of the best segment.
        base_min = channel.get("min_clip_score", 4)
        use_ai = bool(base_min) or channel.get("smart_moments", True)
        analysis = analyze_clip(
            video['title'], raw_words, clip_len, game=video.get("game_name", ""),
            views=video.get("view_count"), niche=niche,
        ) if use_ai else {"score": None, "reason": "", "window": None}

        # AI clip picker: skip clips Groq rates below the channel's bar.
        # Fails open (no key / API error -> clip is kept). The bar drops by 1
        # after every 3 rejections in a run, so a strict scorer can never starve
        # the channel (at most ~6 rejections per run with the default bar of 4).
        min_score = max(1, base_min - ai_rejections // 3) if base_min else 0
        if min_score > 1 and analysis["score"] is not None:
            score = analysis["score"]
            # Learned from analytics: moment types that keep flopping need a
            # higher AI score to get in; ones that do well get a little boost.
            if rl_on and analysis.get("moment_type"):
                bonus = rl_bandit.moment_score_bonus(channel_name, analysis["moment_type"])
                if bonus:
                    logging.info(f"[RL] '{analysis['moment_type']}' moments score {bonus:+d} on this channel.")
                    score += bonus
            logging.info(f"[AI picker] {score}/10 - {analysis['reason']}")
            if score < min_score:
                ai_rejections += 1
                logging.info(f"[-] Below current bar ({min_score}). Skipping clip.")
                if source_type == "twitch":
                    mark_twitch_seen(video['video_id'])
                else:
                    mark_youtube_seen(video['video_id'])
                cleanup_disk()
                continue

        # 3c-bis. RL bandit picks this Short's editing style (layout, punch-ins,
        # fonts, clip length, moment style). `eff` = channel settings + choices.
        rl_choices = {}
        if rl_on:
            try:
                rl_choices = rl_bandit.choose(channel_name, channel)
            except Exception as e:
                logging.warning(f"[RL] choose failed ({e}); using channel defaults.")
        eff = {**channel, **rl_bandit.to_channel_overrides(rl_choices)} if rl_choices else channel

        # 3d. Moment finder: best 15-45 s segment from loudness, motion and speech,
        # cross-checked with Groq's pick, cut on sentence boundaries. It also
        # classifies the moment (funny/clutch/rage/fail/insane) and returns
        # edit hints so the payoff always gets its punch-in.
        moment = None
        if channel.get("smart_moments", True) and clip_len > 0:
            moment = find_best_moment(
                video_path, clip_len, raw_words, analysis.get("window"),
                signal_weights=rl_bandit.moment_weights(rl_choices) if rl_choices else None,
                lengths=rl_bandit.window_lengths(rl_choices) if rl_choices else None,
                ai_type=analysis.get("moment_type"),
                ai_peak=analysis.get("peak"),
            )
            scene = {"start": moment["start"], "end": moment["end"]}
            logging.info(
                f"[moment] {moment['start']:.1f}-{moment['end']:.1f}s of {clip_len:.0f}s "
                f"via {moment['method']}, type={moment.get('moment_type')} "
                f"confidence={moment.get('confidence')}"
                + (f" (peak {moment['peak']}s)" if moment.get("peak") is not None else "")
            )
        clip_start, raw_dur = short_window(scene['start'], scene['end'])
        caption_words = words_for_short(raw_words, clip_start, raw_dur)

        # 3d. Layout: face-on-top split whenever a facecam is found (the
        # channel's preferred Short layout), regardless of the bandit's
        # framing pick; the bandit only decides blur-vs-crop for clips
        # without a facecam. Previously the bandit often picked blur/crop
        # and skipped detection entirely, so split never happened.
        framing = eff.get("framing", "auto")
        facecam = detect_facecam(video_path, clip_start, raw_dur)
        if facecam:
            framing = "split"
            if rl_choices:
                rl_choices = {**rl_choices, "framing": "auto"}  # reward the split arm
        elif framing in ("auto", "split"):
            framing = "blur"
        logging.info(f"[*] Layout: {framing}")

        # 3e. Zoom punch-ins on the loudest hype moments, plus the moment
        # finder's payoff peak (so a quiet clutch still gets its punch-in),
        # with strength matched to the moment type.
        zoom = None
        if eff.get("punch_ins", True):
            peaks = find_hype_moments(video_path, clip_start, raw_dur)
            strength = 0.14
            if moment and moment.get("peak") is not None:
                peak_t = round((moment["peak"] - clip_start) / 1.2, 2)  # Short timeline
                if 0.4 <= peak_t <= raw_dur / 1.2 - 0.7 and all(abs(peak_t - p) >= 1.5 for p in peaks):
                    peaks = sorted(peaks + [peak_t])
                strength = (moment.get("edit_hints") or {}).get("punch_strength", strength)
            zoom = zoom_expressions(peaks, strength=strength)
            if peaks:
                logging.info(f"[*] Punch-ins at {peaks} s (strength {strength})")

        # 4. Process into YouTube Short (9:16 vertical 1080p) — defensive fallback
        out_filename = f"short_{video['video_id']}.mp4"
        processed_path = process_video(
            video_path,
            scene['start'],
            scene['end'],
            out_filename,
            mute_original=mute_audio,
            framing=framing,
            facecam=facecam,
            zoom=zoom,
        )

        # Fallback: if process_video returns None/empty, copy original clip as placeholder
        if not processed_path or not os.path.exists(processed_path):
            processed_path = video_path  # use original downloaded clip as fallback
            if not os.path.exists(processed_path) or not video_path:
                logging.error("[!] Both processed_path and original video_path missing for upload.")
                # Skip upload gracefully rather than passing None to upload_short
                if source_type == "twitch":
                    mark_twitch_seen(video['video_id'])
                else:
                    mark_youtube_seen(video['video_id'])
                cleanup_disk()
                continue
            logging.error("[!] Video processing failed.")
            if source_type == "twitch":
                mark_twitch_seen(video['video_id'])
            else:
                mark_youtube_seen(video['video_id'])
            cleanup_disk()
            continue
            
        # 5. Auto captions: burn speech-based Minecraft-style captions into the
        # already-processed 9:16 Short before it reaches the uploader.
        captioned_path = os.path.join(config.get_processed_dir(), f"captioned_{video['video_id']}.mp4")
        try:
            processed_path = add_captions(
                processed_path, captioned_path,
                font=eff.get("caption_font") or eff.get("headline_font"),
                words=caption_words,
            )
            if not processed_path or not os.path.exists(processed_path):
                raise RuntimeError("Caption generator returned no output file")
            logging.info(f"[+] Auto captions added: {processed_path}")
        except Exception as e:
            logging.error(f"[!] Auto-caption generation failed for video {video['video_id']}: {e}")
            if source_type == "twitch":
                mark_twitch_seen(video['video_id'])
            else:
                mark_youtube_seen(video['video_id'])
            cleanup_disk()
            continue

        # 5b. Quality mastering pass: deband, adaptive sharpen, loudness
        # normalisation (-14 LUFS) and a high-quality upload encode.
        # Never blocks the upload — falls back to the captioned file on failure.
        # Disable per channel with "enhance_quality": false in channels.json.
        # 6. Metadata Generation (Pass the dynamic Niche parameter!)
        # Generated before mastering so the title can be burned in as a headline.
        metadata = generate_metadata(
            video['title'], niche=niche,
            style_hint=rl_bandit.title_style_hint(rl_choices) if rl_choices else None,
            good_titles=good_titles, bad_titles=bad_titles,
            moment_type=(moment or {}).get("moment_type") or analysis.get("moment_type"),
        )

        # Credit the streamer in the description (and on screen, below).
        streamer = (video.get("broadcaster_name") or "").strip()
        if streamer and channel.get("credit_streamer", True):
            link = video.get("url") or f"https://twitch.tv/{streamer.lower()}"
            credit_line = f"🎥 Clip by {streamer} on Twitch: {link}"
            metadata["description"] = f"{credit_line}\n\n{metadata.get('description', '')}"

        if channel.get("enhance_quality", True):
            enhanced_path = os.path.join(config.get_processed_dir(), f"final_{video['video_id']}.mp4")
            processed_path = enhance_video(
                processed_path, enhanced_path,
                headline=metadata.get("title") if channel.get("headline", True) else None,
                framing=framing,
                headline_font=eff.get("headline_font"),
                credit=streamer if channel.get("credit_streamer", True) else None,
            )

        # 7. Scheduled publish time: the learned slot for this Short, else
        # fixed spacing. Either way no day gets more than the daily cap.
        if uploaded_count < len(publish_slots):
            scheduled_time, slot = publish_slots[uploaded_count]
            if rl_choices:
                rl_choices = {**rl_choices, "publish_slot": slot}
        else:
            scheduled_time = base_publish_time + timedelta(hours=uploaded_count * interval_hours)
            while get_scheduled_count_for_day(scheduled_time.date()) >= max_shorts_per_day:
                scheduled_time += timedelta(days=1)
            if rl_choices and rl_bandit:
                rl_choices = {**rl_choices, "publish_slot": rl_bandit.slot_for_time(scheduled_time)}
        
        # 8. Upload & Schedule the Short (YouTube OR Facebook, based on platform)
        try:
            if platform == "facebook":
                # Facebook-only channel: upload to the FB Page, never YouTube.
                fb_id = upload_fb_video(
                    processed_path, metadata,
                    schedule_time=scheduled_time,
                    channel=channel, is_short=True
                )
                uploaded_video_id = fb_id
                record_upload(fb_id, publish_time=scheduled_time, kind="short")  # counts toward the daily cap
                uploaded_count += 1
                logging.info(f"[+] ({uploaded_count}/{shorts_per_run}) Published short/reel for clip {video['video_id']} to Facebook Page (post id {fb_id})!")
                uploads_info.append({
                    "video_id": uploaded_video_id,
                    "title": metadata['title'],
                    "publish_time": scheduled_time.strftime('%Y-%m-%dT%H:%M:%S.000Z')
                })
            else:
                uploaded_video_id = upload_short(
                    processed_path,
                    metadata,
                    schedule_time=scheduled_time,
                    token_info=token_info,
                    token_path=token_path
                )
                uploaded_count += 1
                logging.info(f"[+] ({uploaded_count}/{shorts_per_run}) Successfully uploaded & scheduled clip {video['video_id']} for release at {scheduled_time.strftime('%H:%M')} UTC!")
                if rl_choices:
                    rl_bandit.log_upload(
                        channel_name, uploaded_video_id, scheduled_time, rl_choices,
                        extra={"source_clip": video['video_id'],
                               "length_s": round(raw_dur, 1), "layout": framing,
                               "moment_type": (moment or {}).get("moment_type"),
                               "moment_confidence": (moment or {}).get("confidence"),
                               "title": metadata.get("title"),
                               "streamer": streamer or None,
                               "game": video.get("game_name"),
                               "ai_score": analysis.get("score")},
                    )
                uploads_info.append({
                    "video_id": uploaded_video_id,
                    "title": metadata['title'],
                    "publish_time": scheduled_time.strftime('%Y-%m-%dT%H:%M:%S.000Z')
                })
            if source_type == "twitch":
                mark_twitch_seen(video['video_id'])
            else:
                mark_youtube_seen(video['video_id'])
        except Exception as e:
            logging.error(f"[!] Upload failed for video {video['video_id']}: {e}")
            upload_error = str(e)
            cleanup_disk()
            
            # Detect credentials, OAuth, or connection-related exceptions
            err_str = str(e).lower()
            is_auth_error = any(kw in err_str for kw in ["invalid_grant", "credentials", "token", "unauthorized", "auth"])
            is_network_error = any(kw in err_str for kw in ["transport", "connection", "socket", "timeout"])
            
            if is_auth_error or is_network_error:
                logging.error("[!] Authentication or network error detected. Aborting channel pipeline loop.")
                abort_pipeline = True
                break
                
            # For other transient or video-specific errors, mark seen and continue
            if source_type == "twitch":
                mark_twitch_seen(video['video_id'])
            else:
                mark_youtube_seen(video['video_id'])
            continue
            
        cleanup_disk()
        
        time.sleep(5)
        
    # ======================================================
    # VIDEO PHASE FIRST (user directs videos before shorts)
    # ======================================================
    # Long-form videos are OFF: the channel only posts Shorts (max 3/day).
    # Set "allow_long_videos": true in channels.json to turn them back on.
    videos_per_run = channel.get("videos_per_run", 0) if channel.get("allow_long_videos") else 0
    clips_per_video = channel.get("clips_per_video", 5)
    videos_created = 0

    if videos_per_run > 0 and source_type != "twitch":
        logging.info(f"[-] Long-form compilations need a Twitch source; '{channel_name}' uses '{source_type}'. Skipping video phase.")
    elif videos_per_run > 0 and not abort_pipeline:
        logging.info(f"[*] Video phase: targeting {videos_per_run} long-form video(s) ({clips_per_video} clips each) for '{channel_name}'")
        
        if get_upload_count_today() >= config.MAX_UPLOADS_PER_DAY:
            logging.info("[!] Daily quota limit reached. Skipping video phase.")
        else:
            video_candidates = find_twitch_clips(target_games=target_games)
            cursor = 0

            # Gather clips until the accumulated raw duration lands inside the
            # [min_video_seconds, max_video_seconds] window (20-40 min). This works
            # for every platform (YouTube + Facebook) and stops adding once we'd
            # overshoot the 40-minute ceiling.
            for vidx in range(videos_per_run):
                if get_upload_count_today() >= config.MAX_UPLOADS_PER_DAY:
                    logging.info("[!] Daily quota limit reached during video phase. Stopping video creation.")
                    break

                segments = []
                used_clips = []
                accumulated = 0.0
                while cursor < len(video_candidates) and (
                    accumulated < min_video_seconds or len(segments) < 2
                ):
                    clip = video_candidates[cursor]
                    cursor += 1
                    clip_id = clip["video_id"]

                    # Skip unreasonably short clips before wasting a download
                    if clip.get("duration", 30) < 8:
                        mark_twitch_seen(clip_id)
                        continue

                    clip_path = download_twitch_clip(clip)
                    if not clip_path or not os.path.exists(clip_path):
                        mark_twitch_seen(clip_id)
                        continue

                    seg_range = get_full_clip_range(clip_path)
                    seg_dur = seg_range["duration"]
                    if seg_dur < 8:
                        mark_twitch_seen(clip_id)
                        continue

                    # Don't overshoot the 40-minute ceiling once we already have >= min
                    if accumulated >= min_video_seconds and accumulated + seg_dur > max_video_seconds:
                        # leave this clip for a future video (do NOT mark seen)
                        break

                    segments.append((clip_path, seg_range["start"], seg_range["end"]))
                    used_clips.append(clip)
                    accumulated += seg_dur

                if len(segments) < 2:
                    logging.info("[-] Not enough clips available for another compilation video. Stopping video phase.")
                    break

                logging.info(f"\n>>> Building Long-form Video [{vidx + 1}/{videos_per_run}] from {len(segments)} clips for {channel_name}")
                out_filename = f"video_{datetime.now().strftime('%H%M%S')}_{vidx + 1}.mp4"
                processed_path = process_compilation_video(segments, out_filename, max_duration=max_video_seconds, min_duration=min_video_seconds, use_bgm=use_bgm)

                if not processed_path or not os.path.exists(processed_path):
                    logging.error("[!] Compilation video processing failed.")
                    for c in used_clips:
                        mark_twitch_seen(c["video_id"])
                    cleanup_disk()
                    continue

                # HARD GUARANTEE: every long-form video must be within the
                # [min_video_seconds, max_video_seconds] window (20-40 min).
                actual_dur = get_video_duration(processed_path)
                # 2 s tolerance: container/keyframe rounding (2400.1 s used to fail).
                if actual_dur < min_video_seconds - 2 or actual_dur > max_video_seconds + 2:
                    logging.error(
                        f"[!] Long-form video out of range ({actual_dur:.1f}s not in "
                        f"[{min_video_seconds}s, {max_video_seconds}s]). Discarding and retrying "
                        f"next run to protect the 20-40 min requirement."
                    )
                    for c in used_clips:
                        mark_twitch_seen(c["video_id"])
                    cleanup_disk()
                    continue

                metadata = generate_video_metadata(used_clips[0]["title"], niche=niche)
                scheduled_time = base_publish_time + timedelta(hours=(uploaded_count + videos_created) * interval_hours)

                try:
                    if platform == "facebook":
                        # Facebook-only channel: upload compilation to FB Page.
                        fb_id = upload_fb_video(
                            processed_path, metadata,
                            schedule_time=scheduled_time,
                            channel=channel, is_short=False
                        )
                        uploaded_video_id = fb_id
                        videos_created += 1
                        logging.info(f"[+] ({vidx + 1}/{videos_per_run}) Scheduled compilation video to Facebook Page (post id {fb_id}) for release at {scheduled_time.strftime('%H:%M')} UTC!")
                        uploads_info.append({
                            "video_id": uploaded_video_id,
                            "title": metadata['title'],
                            "publish_time": scheduled_time.strftime('%Y-%m-%dT%H:%M:%S.000Z'),
                            "type": "video"
                        })
                    else:
                        uploaded_video_id = upload_video(
                            processed_path,
                            metadata,
                            schedule_time=scheduled_time,
                            token_info=token_info,
                            token_path=token_path
                        )
                        videos_created += 1
                        logging.info(f"[+] ({vidx + 1}/{videos_per_run}) Successfully uploaded & scheduled compilation video for release at {scheduled_time.strftime('%H:%M')} UTC!")
                        uploads_info.append({
                            "video_id": uploaded_video_id,
                            "title": metadata['title'],
                            "publish_time": scheduled_time.strftime('%Y-%m-%dT%H:%M:%S.000Z'),
                            "type": "video"
                        })

                    for c in used_clips:
                        mark_twitch_seen(c["video_id"])
                except Exception as e:
                    logging.error(f"[!] Video upload failed for compilation {out_filename}: {e}")
                    if not upload_error:
                        upload_error = str(e)
                    for c in used_clips:
                        mark_twitch_seen(c["video_id"])

                    # Detect credentials, OAuth, or connection-related exceptions
                    err_str = str(e).lower()
                    is_auth_error = any(kw in err_str for kw in ["invalid_grant", "credentials", "token", "unauthorized", "auth"])
                    is_network_error = any(kw in err_str for kw in ["transport", "connection", "socket", "timeout"])

                    if is_auth_error or is_network_error:
                        logging.error("[!] Authentication or network error detected during video phase. Aborting video phase.")
                        break

                cleanup_disk()
                time.sleep(5)

    status = "Success"
    if upload_error:
        if uploaded_count > 0:
            status = "Partial Success"
        else:
            status = "Failed"
            
    return {
        "channel_name": channel_name,
        "shorts_created": uploaded_count,
        "videos_created": videos_created,
        "uploads": uploads_info,
        "status": status,
        "error": upload_error
    }

def print_report(report):
    print("\n" + "=" * 60)
    print("                 AUTOMATION BATCH RUN REPORT")
    print("=" * 60)
    for r in report:
        print(f"Channel Name:   {r['channel_name']}")
        print(f"Status:         {r['status']}")
        print(f"Shorts Created: {r['shorts_created']}")
        print(f"Videos Created: {r.get('videos_created', 0)}")
        if r['uploads']:
            print("Scheduled Uploads:")
            for u in r['uploads']:
                print(f"  - [{u['video_id']}] ({u.get('type', 'short')}) {u['title']} (Publish: {u['publish_time']})")
        if r['error']:
            print(f"Error:          {r['error']}")
        print("-" * 60)
    print("=" * 60 + "\n")

def save_report(report):
    report_dir = os.path.join(config.DATA_DIR, "reports")
    os.makedirs(report_dir, exist_ok=True)
    report_file = os.path.join(report_dir, f"report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json")
    latest_report_file = os.path.join(config.DATA_DIR, "latest_run_report.json")
    
    report_data = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "summary": report
    }
    
    for fpath in [report_file, latest_report_file]:
        with open(fpath, "w", encoding="utf-8") as f:
            json.dump(report_data, f, indent=4)
            
    logging.info(f"[+] Run report saved to {latest_report_file}")

def run_multi_channel(channels_file="channels.json", default_count=6, default_gap=2, channel_filter=None):
    if not os.path.exists(channels_file):
        logging.error(f"Channels configuration file '{channels_file}' does not exist.")
        sys.exit(1)
        
    with open(channels_file, "r", encoding="utf-8") as f:
        try:
            channels = json.load(f)
        except Exception as e:
            logging.error(f"Failed to parse channels configuration file: {e}")
            sys.exit(1)
            
    if not isinstance(channels, list):
        logging.error("Channels configuration must be a JSON array of channel objects.")
        sys.exit(1)

    # Optional single-channel filter (used by parallel matrix jobs)
    if channel_filter:
        channels = [c for c in channels if c.get("channel_name") == channel_filter]
        if not channels:
            logging.error(f"Channel '{channel_filter}' not found in configuration.")
            sys.exit(1)
        
    logging.info(f"[*] Loaded {len(channels)} channel configurations from '{channels_file}'.")
    
    report = []
    
    for channel in channels:
        channel_name = channel.get("channel_name", "Unknown Channel")
        try:
            res = run_channel_pipeline(channel, default_count=default_count, default_gap=default_gap)
            report.append(res)
        except Exception as e:
            logging.error(f"[!] Pipeline failed for channel '{channel_name}': {e}", exc_info=True)
            report.append({
                "channel_name": channel_name,
                "shorts_created": 0,
                "uploads": [],
                "status": "Failed",
                "error": str(e)
            })
            
    print_report(report)
    save_report(report)
    
    # Send execution summary notification
    try:
        notify_report(report)
    except Exception as e:
        logging.error(f"[!] Failed to execute notification flow: {e}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Multi-Channel YouTube Shorts Scheduled Automation Pipeline")
    parser.add_argument("--channels", type=str, default="channels.json", help="Path to channels.json configuration file")
    parser.add_argument("--count", type=int, default=6, help="Default number of Shorts to generate and schedule in one daily batch run (default: 6)")
    parser.add_argument("--gap", type=int, default=2, help="Default minimum gap in hours between scheduled video releases (default: 2)")
    parser.add_argument("--loop", action="store_true", help="Run continuously in 24/7 loop mode instead of single trigger mode")
    parser.add_argument("--channel", type=str, default=None, help="Run only this single channel (used by parallel matrix jobs)")
    args = parser.parse_args()

    print("[Bot] Multi-Channel YouTube Shorts Scheduled Automation Bot Initiated [Bot]")

    if args.loop:
        logging.info("[*] Running in continuous loop mode...")
        while True:
            try:
                run_multi_channel(channels_file=args.channels, default_count=args.count, default_gap=args.gap, channel_filter=args.channel)
                logging.info("[*] Sleeping 24 hours until next daily batch cycle...")
                time.sleep(86400)
            except Exception as e:
                logging.error(f"[!] Pipeline crashed: {e}")
                time.sleep(300)
    else:
        logging.info(f"[*] Running multi-channel scheduled batch mode...")
        run_multi_channel(channels_file=args.channels, default_count=args.count, default_gap=args.gap, channel_filter=args.channel)
        sys.exit(0)
