"""
Reward step for the editing bandit (run before each pipeline run).

For every Short in rl_log.json that has been public for at least
--min-age-hours (default 72), this reads how it performed and teaches the bandit:

  * Best:     YouTube Analytics API (needs the yt-analytics.readonly scope in the
              channel's token; re-run gen_token.py once to add it)
              -> views, engagedViews (viewers who did not swipe away),
                 averageViewPercentage, watch time, likes, comments, shares,
                 subscribersGained
  * Fallback: YouTube Data API with YOUTUBE_API_KEY -> views, likes, comments

Reward (0..1), built for channel growth (reach first, then holding viewers):
  with analytics:  0.30 * views vs channel median
                 + 0.25 * stayed-to-watch rate (engaged/views) vs channel median
                 + 0.30 * retention (25% watched = 0, 100% = 1)
                 + 0.15 * interactions per 1k views (likes, comments x2, shares x3, subs x10)
  views only:      0.65 * views vs channel median + 0.35 * likes/comments per view

Each score also teaches the content stats (streamer, game, moment type) and
the title examples, and rl_report.md is rewritten with what is working.

Usage:
    python -m rl.update_rewards --channels channels.json --channel MinecraftShorts2
"""
import argparse
import json
import logging
import os
import statistics
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402  (also writes channel tokens from env vars)
from rl import bandit  # noqa: E402

ANALYTICS_SCOPE = "https://www.googleapis.com/auth/yt-analytics.readonly"
MAX_TRACKED_VIEWS = 60


# ----------------------------------------------------------------------------
# Metrics
# ----------------------------------------------------------------------------
def _token_path(channel):
    creds_config = channel.get("youtube_oauth_credentials")
    if isinstance(creds_config, str) and os.path.exists(creds_config):
        return creds_config
    sanitized = "".join(c if c.isalnum() else "_" for c in channel["channel_name"])
    return os.path.join(config.DATA_DIR, "channels", sanitized, "token.json")


def fetch_analytics(channel, video_ids, start_date):
    """Retention etc. from the YouTube Analytics API, or None if not authorised."""
    path = _token_path(channel)
    if not os.path.exists(path):
        logging.info("[RL] No token file; skipping YouTube Analytics.")
        return None
    try:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        with open(path, "r", encoding="utf-8") as f:
            info = json.load(f)
        granted = info.get("scopes") or []
        if isinstance(granted, str):
            granted = granted.split()
        if ANALYTICS_SCOPE not in granted:
            logging.info("[RL] Token has no analytics permission yet (re-run gen_token.py). "
                         "Using public views instead.")
            return None
        creds = Credentials.from_authorized_user_info(info)
        yta = build("youtubeAnalytics", "v2", credentials=creds, cache_discovery=False)
        rows = {}
        for i in range(0, len(video_ids), 200):
            batch = video_ids[i:i + 200]
            resp = yta.reports().query(
                ids="channel==MINE",
                startDate=start_date,
                endDate=datetime.now(timezone.utc).date().isoformat(),
                metrics=("views,engagedViews,averageViewPercentage,averageViewDuration,"
                         "estimatedMinutesWatched,subscribersGained,likes,comments,shares"),
                dimensions="video",
                filters="video==" + ",".join(batch),
                maxResults=200,
            ).execute()
            names = [h["name"] for h in resp.get("columnHeaders", [])]
            for r in resp.get("rows", []) or []:
                rec = dict(zip(names, r))
                rows[rec["video"]] = {
                    "views": int(rec.get("views") or 0),
                    "engaged_views": int(rec.get("engagedViews") or 0),
                    "avg_view_pct": float(rec.get("averageViewPercentage") or 0.0),
                    "avg_view_sec": float(rec.get("averageViewDuration") or 0.0),
                    "minutes": float(rec.get("estimatedMinutesWatched") or 0.0),
                    "subs": int(rec.get("subscribersGained") or 0),
                    "likes": int(rec.get("likes") or 0),
                    "comments": int(rec.get("comments") or 0),
                    "shares": int(rec.get("shares") or 0),
                    "source": "analytics",
                }
        return rows
    except Exception as e:
        logging.warning(f"[RL] YouTube Analytics failed ({e}); using public views instead.")
        return None


def fetch_public_stats(video_ids, with_titles=False):
    """Public stats (and titles) via the Data API. Titles come back under "_title"."""
    key = config.YOUTUBE_API_KEY
    if not key:
        logging.warning("[RL] No YOUTUBE_API_KEY; cannot read public stats.")
        return {}
    try:
        from googleapiclient.discovery import build
        yt = build("youtube", "v3", developerKey=key, cache_discovery=False)
        rows = {}
        part = "statistics,snippet" if with_titles else "statistics"
        for i in range(0, len(video_ids), 50):
            resp = yt.videos().list(part=part, id=",".join(video_ids[i:i + 50])).execute()
            for item in resp.get("items", []):
                st = item.get("statistics", {})
                rows[item["id"]] = {
                    "views": int(st.get("viewCount") or 0),
                    "likes": int(st.get("likeCount") or 0),
                    "comments": int(st.get("commentCount") or 0),
                    "source": "public",
                }
                if with_titles:
                    rows[item["id"]]["_title"] = (item.get("snippet") or {}).get("title")
        return rows
    except Exception as e:
        logging.warning(f"[RL] Public stats failed: {e}")
        return {}


# ----------------------------------------------------------------------------
# Reward
# ----------------------------------------------------------------------------
def stay_rate(m):
    """Share of viewers who kept watching instead of swiping away (Shorts)."""
    views = m.get("views", 0)
    if m.get("source") != "analytics" or not views or m.get("engaged_views") is None:
        return None
    return min(1.0, max(0.0, m["engaged_views"] / views))


def compute_reward(m, median_views, median_stay=None):
    views = max(0, m.get("views", 0))
    views_rel = views / (views + max(1.0, median_views))          # 0.5 = median
    if m.get("source") == "analytics" and views > 0:
        # 25% watched -> 0, 100% -> 1 (Shorts can loop past 100%; capped at 1)
        retention = min(1.0, max(0.0, (m.get("avg_view_pct", 0.0) - 25.0) / 75.0))
        stay = stay_rate(m) or 0.0
        stay_rel = stay / (stay + max(0.02, median_stay or 0.25))  # 0.5 = channel median
        per_1k = (m.get("likes", 0) + 2 * m.get("comments", 0) + 3 * m.get("shares", 0)
                  + 10 * m.get("subs", 0)) / views * 1000
        interact = min(1.0, per_1k / 40.0)
        return 0.30 * views_rel + 0.25 * stay_rel + 0.30 * retention + 0.15 * interact
    like_rel = min(1.0, ((m.get("likes", 0) + 2 * m.get("comments", 0)) / views) / 0.06) if views else 0.0
    return 0.65 * views_rel + 0.35 * like_rel


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def update_channel(channel, min_age_hours=72, max_age_days=28):
    name = channel["channel_name"]
    log = bandit.load_log(name)
    if not log:
        logging.info(f"[RL] {name}: nothing logged yet.")
        return 0
    state = bandit.load_state(name)
    if not state.get("backfilled_v2"):
        n = bandit.backfill(state, log)
        bandit.save_state(name, state)
        bandit.write_report(name, state, log)
        logging.info(f"[RL] {name}: learned publish times and moment types from {n} past Shorts.")
    now = datetime.now(timezone.utc)
    ready, expired = [], 0
    for entry in log:
        if entry.get("rewarded"):
            continue
        try:
            published = datetime.fromisoformat(entry["publish_time"].replace("Z", "+00:00"))
        except Exception:
            entry["rewarded"], entry["reward"] = True, None
            continue
        age = now - published
        if age > timedelta(days=max_age_days):
            entry["rewarded"], entry["reward"], entry["note"] = True, None, "expired"
            expired += 1
        elif age >= timedelta(hours=min_age_hours):
            ready.append((entry, published))
    if not ready:
        if expired:
            bandit.save_log(name, log)
        logging.info(f"[RL] {name}: no Shorts old enough to score yet.")
        return 0

    ids = [e["video_id"] for e, _ in ready]
    start = min(p for _, p in ready).date().isoformat()
    metrics = fetch_analytics(channel, ids, start) or {}
    missing = [i for i in ids if i not in metrics]
    if missing:
        metrics.update(fetch_public_stats(missing))
    # Titles feed the title writer's "what worked" examples.
    # Includes recently scored Shorts from before titles were saved (one-time).
    need = [e for e, _ in ready] + [e for e in log[-80:] if e.get("reward") is not None]
    no_title = list(dict.fromkeys(e["video_id"] for e in need if not e.get("title")))
    if no_title:
        titles = {vid: row.get("_title") for vid, row in
                  fetch_public_stats(no_title, with_titles=True).items()}
        for e in need:
            if not e.get("title") and titles.get(e["video_id"]):
                e["title"] = titles[e["video_id"]]

    state = bandit.load_state(name)
    batch_views = [metrics[i]["views"] for i in ids if i in metrics]
    history = state.get("recent_views", []) + batch_views
    median_views = statistics.median(history) if history else 1.0
    batch_stay = [r for r in (stay_rate(metrics[i]) for i in ids if i in metrics) if r is not None]
    stay_history = state.get("recent_stay", []) + batch_stay
    median_stay = statistics.median(stay_history) if stay_history else None

    scored = 0
    for entry, published in ready:
        m = metrics.get(entry["video_id"])
        if not m:
            continue   # stats not available yet (e.g. still processing); try next run
        reward = compute_reward(m, median_views, median_stay)
        choices = dict(entry.get("choices") or {})
        if "publish_slot" not in choices:   # Shorts logged before slots were learned
            choices["publish_slot"] = bandit.slot_for_time(published.astimezone(timezone.utc))
        bandit.update(state, choices, reward)
        bandit.update_content(state, {
            "streamer": entry.get("streamer"),
            "game": entry.get("game"),
            "moment_type": entry.get("moment_type"),
        }, reward)
        entry.update({"rewarded": True, "reward": round(reward, 4), "metrics": m,
                      "scored_at": now.isoformat()})
        scored += 1
        logging.info(f"[RL] {entry['video_id']}: reward {reward:.2f} "
                     f"({m['source']}, views {m['views']}"
                     + (f", watched {m['avg_view_pct']:.0f}%, stayed {stay_rate(m) or 0:.0%}"
                        if m.get("source") == "analytics" else "") + ")")

    state["recent_views"] = history[-MAX_TRACKED_VIEWS:]
    state["recent_stay"] = stay_history[-MAX_TRACKED_VIEWS:]
    bandit.save_state(name, state)
    bandit.save_log(name, log)
    bandit.write_report(name, state, log)
    logging.info(f"[RL] {name}: scored {scored} Short(s), median views {median_views:.0f}. Current beliefs:\n"
                 + bandit.summary(state))
    return scored


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    p = argparse.ArgumentParser(description="Score uploaded Shorts and update the editing bandit.")
    p.add_argument("--channels", default="channels.json")
    p.add_argument("--channel", default=None, help="only this channel_name")
    p.add_argument("--min-age-hours", type=float, default=72)
    p.add_argument("--max-age-days", type=float, default=28)
    args = p.parse_args()

    with open(args.channels, "r", encoding="utf-8") as f:
        channels = json.load(f)
    for ch in channels:
        if args.channel and ch.get("channel_name") != args.channel:
            continue
        if not bandit.is_enabled(ch):
            continue
        try:
            update_channel(ch, args.min_age_hours, args.max_age_days)
        except Exception as e:   # never block the upload run
            logging.warning(f"[RL] {ch.get('channel_name')}: reward update failed: {e}")


if __name__ == "__main__":
    main()
