"""
Editing-style bandit: learns which editing and clipping choices make Shorts that
people actually watch.

How it works (a multi-armed bandit, the simplest form of reinforcement learning):

  * ACTIONS  - for every Short, one option is picked in each DIMENSION below
               (layout, punch-ins, fonts, clip length, how the moment finder
               weighs loudness / motion / speech).
  * POLICY   - Thompson sampling: every option keeps a Beta(a, b) belief about
               how good it is; we draw a sample from each and take the best.
               Options with little data have wide beliefs, so they still get
               tried (exploration); proven options win most draws (exploitation).
               A small `explore` share of picks is fully random on top of that.
  * REWARD   - 72 h after a Short goes public, rl/update_rewards.py reads its
               analytics (views, how many viewers stayed instead of swiping
               away, % watched, likes, comments, shares, subscribers gained),
               turns them into a score from 0 to 1, and adds it to the beliefs
               of the options that Short used.
  * CONTENT  - the same rewards also teach which streamers, games and moment
               types (funny / clutch / rage / fail / insane) do well. The
               pipeline uses that to try the most promising clips first and to
               be stricter with moment types that flop.
  * TITLES   - the best and worst performing titles are passed to the title
               writer as examples, and the title style is learned like an arm.
  * TIMING   - the publish hour (UTC slot) is learned too: each day's Shorts go
               out in the slots that have brought the most views.
  * MEMORY   - data/channels/<channel>/rl_state.json (beliefs) and rl_log.json
               (which options each uploaded Short used). The GitHub Actions
               workflow commits both back to the repo, so learning survives runs.

Per-channel settings in channels.json (all optional):

    "rl": {
      "enabled": true,              # default true for YouTube channels
      "fixed": ["headline_font"],   # dimensions to NOT learn; the channel's own
                                    # value (or the pipeline default) is used
      "explore": 0.05               # share of fully random picks per dimension
    }

Everything fails open: if the state can't be read or written, the pipeline uses
the channel's normal settings.
"""
import json
import logging
import os
import random
from datetime import datetime, timezone

import config

# ----------------------------------------------------------------------------
# What the bandit can choose
# ----------------------------------------------------------------------------
DIMENSIONS = {
    "framing": ["auto", "blur", "crop"],
    "punch_ins": ["on", "off"],
    "headline_font": ["luckiest", "anton", "bangers", "bebas"],
    "caption_font": ["luckiest", "anton", "bangers", "bebas"],
    "clip_length": ["short", "medium", "long"],
    "moment_style": ["balanced", "audio", "speech", "action"],
    "title_style": ["curiosity", "shock", "funny", "question", "hype"],
    # Publish hour in UTC. Picked by choose_slots(), not choose().
    "publish_slot": ["00", "03", "06", "09", "12", "15", "18", "21"],
}

# Dimensions choose() leaves to other helpers.
_SCHEDULE_DIMS = {"publish_slot"}

# What each title style asks the title writer for.
TITLE_STYLES = {
    "curiosity": "Open a curiosity gap: hint at the payoff without giving it away (e.g. 'He did NOT expect this...').",
    "shock": "Lead with the most shocking or extreme part of the moment, in strong words.",
    "funny": "Make it funny and playful; tease the joke or the fail.",
    "question": "Phrase it as a short question the viewer wants answered.",
    "hype": "High energy hype: caps on one key word, clutch / insane / unreal vibe.",
}

# Content features the rewards teach (filled from the log, not chosen).
CONTENT_KEYS = ("streamer", "game", "moment_type")

# clip_length -> candidate window lengths (seconds) for the moment finder
CLIP_LENGTHS = {
    "short": (15.0, 20.0, 25.0),
    "medium": (25.0, 30.0, 35.0),
    "long": (35.0, 40.0, 45.0),
}

# moment_style -> (audio, motion, speech) weights of the excitement curve
MOMENT_WEIGHTS = {
    "balanced": (0.45, 0.25, 0.30),   # the hand-tuned original
    "audio": (0.60, 0.15, 0.25),      # loud reactions, screams, blasts
    "speech": (0.30, 0.15, 0.55),     # funny lines, hype words, laughing
    "action": (0.35, 0.45, 0.20),     # on-screen action and fights
}

DEFAULT_EXPLORE = 0.05   # only 3 Shorts/day, so keep pure-random tests rare
DECAY = 0.995   # older evidence fades slowly, so the bandit can follow trends


# ----------------------------------------------------------------------------
# Files
# ----------------------------------------------------------------------------
def _channel_dir(channel_name):
    sanitized = "".join(c if c.isalnum() else "_" for c in channel_name)
    path = os.path.join(config.DATA_DIR, "channels", sanitized)
    os.makedirs(path, exist_ok=True)
    return path


def state_path(channel_name):
    return os.path.join(_channel_dir(channel_name), "rl_state.json")


def log_path(channel_name):
    return os.path.join(_channel_dir(channel_name), "rl_log.json")


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        logging.warning(f"[RL] Could not read {path}: {e}")
        return default


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def new_state():
    return {
        "version": 1,
        "arms": {dim: {opt: {"a": 1.0, "b": 1.0, "n": 0} for opt in opts}
                 for dim, opts in DIMENSIONS.items()},
        "recent_views": [],
        "recent_stay": [],
        "content": {k: {} for k in CONTENT_KEYS},
        "rewards_total": 0,
        "updated_at": None,
    }


def load_state(channel_name):
    state = _read_json(state_path(channel_name), None) or new_state()
    # Add any dimension/option introduced after the state file was created.
    for dim, opts in DIMENSIONS.items():
        arms = state.setdefault("arms", {}).setdefault(dim, {})
        for opt in opts:
            arms.setdefault(opt, {"a": 1.0, "b": 1.0, "n": 0})
    state.setdefault("recent_views", [])
    state.setdefault("recent_stay", [])
    content = state.setdefault("content", {})
    for k in CONTENT_KEYS:
        content.setdefault(k, {})
    state.setdefault("rewards_total", 0)
    return state


def save_state(channel_name, state):
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    _write_json(state_path(channel_name), state)


def load_log(channel_name):
    return _read_json(log_path(channel_name), [])


def save_log(channel_name, log):
    _write_json(log_path(channel_name), log)


# ----------------------------------------------------------------------------
# Policy
# ----------------------------------------------------------------------------
def is_enabled(channel):
    if (channel.get("platform") or "youtube").lower() != "youtube":
        return False
    return bool((channel.get("rl") or {}).get("enabled", True))


def choose(channel_name, channel, rng=None):
    """Pick one option per dimension. Returns e.g. {"framing": "blur", ...}."""
    rng = rng or random.Random()
    rl_cfg = channel.get("rl") or {}
    fixed = set(rl_cfg.get("fixed") or [])
    explore = float(rl_cfg.get("explore", DEFAULT_EXPLORE))
    try:
        state = load_state(channel_name)
    except Exception as e:
        logging.warning(f"[RL] State unavailable ({e}); using channel defaults.")
        return {}

    choices = {}
    for dim, opts in DIMENSIONS.items():
        if dim in fixed or dim in _SCHEDULE_DIMS:
            continue
        if rng.random() < explore:
            choices[dim] = rng.choice(opts)
            continue
        arms = state["arms"][dim]
        draws = {opt: rng.betavariate(max(arms[opt]["a"], 1e-3), max(arms[opt]["b"], 1e-3))
                 for opt in opts}
        choices[dim] = max(draws, key=draws.get)
    logging.info(f"[RL] Editing choices: {choices}")
    return choices


def to_channel_overrides(choices):
    """Map choices onto the channels.json keys the pipeline already reads."""
    out = {}
    if "framing" in choices:
        out["framing"] = choices["framing"]
    if "punch_ins" in choices:
        out["punch_ins"] = choices["punch_ins"] == "on"
    if "headline_font" in choices:
        out["headline_font"] = choices["headline_font"]
    if "caption_font" in choices:
        out["caption_font"] = choices["caption_font"]
    return out


def title_style_hint(choices):
    return TITLE_STYLES.get((choices or {}).get("title_style"))


def choose_slots(channel_name, channel, n, now=None, min_lead_hours=1.0,
                 day_has_room=None, rng=None):
    """Pick publish times for the next `n` Shorts.

    Thompson-samples the publish_slot arms and returns up to `n` (datetime,
    slot) pairs, each at the next occurrence of a different slot hour at least
    `min_lead_hours` from now, sorted by time. `day_has_room(date, taken)` can
    veto a slot whose day is already full (daily cap). Returns [] when slots are
    disabled or the state can't be read (caller falls back to fixed spacing).
    """
    if n <= 0:
        return []
    from datetime import timedelta
    rng = rng or random.Random()
    rl_cfg = channel.get("rl") or {}
    if "publish_slot" in set(rl_cfg.get("fixed") or []):
        return []
    slots = [s for s in (rl_cfg.get("publish_slots") or DIMENSIONS["publish_slot"])
             if s in DIMENSIONS["publish_slot"]] or DIMENSIONS["publish_slot"]
    explore = float(rl_cfg.get("explore", DEFAULT_EXPLORE))
    try:
        arms = load_state(channel_name)["arms"]["publish_slot"]
    except Exception as e:
        logging.warning(f"[RL] Slot state unavailable ({e}); using fixed spacing.")
        return []
    now = now or datetime.now(timezone.utc)
    earliest = now + timedelta(hours=min_lead_hours)

    def next_time(slot):
        t = earliest.replace(hour=int(slot), minute=0, second=0, microsecond=0)
        if t < earliest:
            t += timedelta(days=1)
        return t

    score = {}
    for slot in slots:
        if rng.random() < explore:
            score[slot] = rng.random()
        else:
            arm = arms.get(slot, {"a": 1.0, "b": 1.0})
            score[slot] = rng.betavariate(max(arm["a"], 1e-3), max(arm["b"], 1e-3))
    picked, per_day = [], {}
    for slot in sorted(slots, key=score.get, reverse=True):
        t = next_time(slot)
        taken = per_day.get(t.date(), 0)
        if day_has_room and not day_has_room(t.date(), taken):
            continue
        picked.append((t, slot))
        per_day[t.date()] = taken + 1
        if len(picked) >= n:
            break
    picked.sort()
    logging.info("[RL] Publish slots (UTC): " + ", ".join(f"{t:%a %H:%M}" for t, _ in picked))
    return picked


# ----------------------------------------------------------------------------
# Content learning (streamer / game / moment type)
# ----------------------------------------------------------------------------
def _content_stats(state, key, value):
    if not value:
        return None
    return (state.get("content") or {}).get(key, {}).get(str(value).strip().lower())


def _overall_mean(state):
    """Channel-wide average reward, from whichever content table has most data."""
    best_n, best_sum = 0.0, 0.0
    for table in (state.get("content") or {}).values():
        n = sum(v["n"] for v in table.values())
        if n > best_n:
            best_n, best_sum = n, sum(v["sum"] for v in table.values())
    return best_sum / best_n if best_n else 0.5


def content_mean(state, key, value, min_n=1):
    st = _content_stats(state, key, value)
    if not st or st["n"] < min_n:
        return None
    return st["sum"] / st["n"]


def update_content(state, features, reward):
    """Teach the content stats (decayed sums, like the arms)."""
    reward = min(1.0, max(0.0, float(reward)))
    content = state.setdefault("content", {})
    for key in CONTENT_KEYS:
        table = content.setdefault(key, {})
        for st in table.values():
            st["sum"] *= DECAY
            st["n"] *= DECAY
        value = (features or {}).get(key)
        if not value:
            continue
        st = table.setdefault(str(value).strip().lower(), {"sum": 0.0, "n": 0.0})
        st["sum"] += reward
        st["n"] += 1.0


def slot_for_time(t):
    """The publish_slot an hour falls in (slots are 3 h apart)."""
    return f"{(t.hour // 3) * 3:02d}"


def backfill(state, log):
    """One-time: teach the new parts (publish slots, content) from Shorts that
    were already scored before they existed. Safe to call every run."""
    if state.get("backfilled_v2"):
        return 0
    n = 0
    slot_arms = state["arms"]["publish_slot"]
    for e in log:
        r = e.get("reward")
        if r is None:
            continue
        try:
            t = datetime.fromisoformat(str(e["publish_time"]).replace("Z", "+00:00"))
            arm = slot_arms[slot_for_time(t.astimezone(timezone.utc))]
            arm["a"] += r
            arm["b"] += 1.0 - r
            arm["n"] += 1
        except Exception:
            pass
        update_content(state, {"streamer": e.get("streamer"), "game": e.get("game"),
                               "moment_type": e.get("moment_type")}, r)
        n += 1
    state["backfilled_v2"] = True
    return n


def rank_candidates(channel_name, videos, rng=None):
    """Order candidate clips so the most promising are processed first.

    Mixes a Thompson sample of the streamer's and game's past rewards with the
    clip's Twitch view rank. Unknown streamers get the channel's average, so new
    creators still get a fair shot. Returns the list unchanged if nothing has
    been learned yet.
    """
    if not videos:
        return videos
    rng = rng or random.Random()
    try:
        state = load_state(channel_name)
    except Exception:
        return videos
    streamers = (state.get("content") or {}).get("streamer") or {}
    if sum(v["n"] for v in streamers.values()) < 5:
        return videos
    base = _overall_mean(state)

    def sample(key, value):
        st = _content_stats(state, key, value)
        if not st or st["n"] < 1:
            return base
        a = 1.0 + st["sum"]
        b = 1.0 + max(0.0, st["n"] - st["sum"])
        return rng.betavariate(a, b)

    by_views = sorted(range(len(videos)), key=lambda i: videos[i].get("view_count") or 0)
    view_pct = {i: (r + 1) / len(videos) for r, i in enumerate(by_views)}
    keyed = []
    for i, v in enumerate(videos):
        k = (0.45 * sample("streamer", v.get("broadcaster_name"))
             + 0.15 * sample("game", v.get("game_name"))
             + 0.40 * view_pct[i])
        keyed.append((k, i))
    keyed.sort(reverse=True)
    out = [videos[i] for _, i in keyed]
    logging.info("[RL] Candidate order (top 5): " + ", ".join(
        f"{(v.get('broadcaster_name') or '?')}" for v in out[:5]))
    return out


def moment_score_bonus(channel_name, moment_type, min_n=5):
    """-1, 0 or +1 added to the AI clip score, from how this moment type did."""
    try:
        state = load_state(channel_name)
    except Exception:
        return 0
    mean = content_mean(state, "moment_type", moment_type, min_n=min_n)
    if mean is None:
        return 0
    diff = mean - _overall_mean(state)
    if diff >= 0.08:
        return 1
    if diff <= -0.08:
        return -1
    return 0


def title_examples(channel_name, top=5, bottom=3, window=80):
    """(best titles, worst titles) of recent scored Shorts, for the title writer."""
    try:
        log = load_log(channel_name)
    except Exception:
        return [], []
    scored = [e for e in log[-window:] if e.get("reward") is not None and e.get("title")]
    if len(scored) < top + bottom:
        return [], []
    scored.sort(key=lambda e: e["reward"], reverse=True)
    clean = lambda t: t.replace("#shorts", "").strip()
    return [clean(e["title"]) for e in scored[:top]], [clean(e["title"]) for e in scored[-bottom:]]


def window_lengths(choices):
    return CLIP_LENGTHS.get((choices or {}).get("clip_length"))


def moment_weights(choices):
    return MOMENT_WEIGHTS.get((choices or {}).get("moment_style"))


def log_upload(channel_name, video_id, publish_time, choices, extra=None):
    """Remember which options an uploaded Short used, so it can be rewarded later."""
    if not choices or not video_id:
        return
    try:
        log = load_log(channel_name)
        entry = {
            "video_id": video_id,
            "publish_time": publish_time.astimezone(timezone.utc).isoformat()
            if isinstance(publish_time, datetime) else str(publish_time),
            "choices": choices,
            "rewarded": False,
        }
        if extra:
            entry.update(extra)
        log.append(entry)
        save_log(channel_name, log)
    except Exception as e:
        logging.warning(f"[RL] Could not log upload {video_id}: {e}")


# ----------------------------------------------------------------------------
# Learning
# ----------------------------------------------------------------------------
def update(state, choices, reward):
    """Add one reward (0..1) to every option a Short used."""
    reward = min(1.0, max(0.0, float(reward)))
    for dim, opts in state["arms"].items():
        for arm in opts.values():   # slow forgetting keeps the bandit adaptable
            arm["a"] = 1.0 + (arm["a"] - 1.0) * DECAY
            arm["b"] = 1.0 + (arm["b"] - 1.0) * DECAY
        opt = (choices or {}).get(dim)
        if opt in opts:
            opts[opt]["a"] += reward
            opts[opt]["b"] += 1.0 - reward
            opts[opt]["n"] += 1
    state["rewards_total"] = state.get("rewards_total", 0) + 1


def summary(state):
    """Human-readable table of what the bandit currently believes."""
    lines = []
    for dim, opts in state["arms"].items():
        ranked = sorted(opts.items(), key=lambda kv: kv[1]["a"] / (kv[1]["a"] + kv[1]["b"]), reverse=True)
        cells = [f"{opt} {arm['a'] / (arm['a'] + arm['b']):.2f} (n={arm['n']})" for opt, arm in ranked]
        lines.append(f"  {dim:<14} " + " | ".join(cells))
    for key in CONTENT_KEYS:
        table = (state.get("content") or {}).get(key) or {}
        ranked = sorted(((v["sum"] / v["n"], k, v["n"]) for k, v in table.items() if v["n"] >= 2),
                        reverse=True)
        if ranked:
            cells = [f"{k} {m:.2f} (n={n:.0f})" for m, k, n in ranked[:6]]
            lines.append(f"  {key:<14} " + " | ".join(cells))
    return "\n".join(lines)


def write_report(channel_name, state, log):
    """Plain-English rl_report.md: what is working on this channel right now."""
    def mean(arm):
        return arm["a"] / (arm["a"] + arm["b"])

    out = [f"# What is working on {channel_name}", "",
           f"Updated {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC from "
           f"{state.get('rewards_total', 0)} scored Shorts. Scores run 0-1; higher is better.", ""]
    out += ["## Editing and posting choices", "", "| Choice | Best | Worst |", "|---|---|---|"]
    for dim, opts in state["arms"].items():
        tried = {k: v for k, v in opts.items() if v["n"] > 0}
        if len(tried) < 2:
            continue
        ranked = sorted(tried.items(), key=lambda kv: mean(kv[1]), reverse=True)
        best, worst = ranked[0], ranked[-1]
        label = f"{best[0]} UTC" if dim == "publish_slot" else best[0]
        wlabel = f"{worst[0]} UTC" if dim == "publish_slot" else worst[0]
        out.append(f"| {dim} | {label} ({mean(best[1]):.2f}, {best[1]['n']} Shorts) | "
                   f"{wlabel} ({mean(worst[1]):.2f}, {worst[1]['n']} Shorts) |")
    for key, title in (("moment_type", "Moment types"), ("streamer", "Streamers"), ("game", "Games")):
        table = (state.get("content") or {}).get(key) or {}
        ranked = sorted(((v["sum"] / v["n"], k, v["n"]) for k, v in table.items() if v["n"] >= 2),
                        reverse=True)
        if not ranked:
            continue
        out += ["", f"## {title}", ""]
        out += [f"- {k}: {m:.2f} ({n:.0f} Shorts)" for m, k, n in ranked[:10]]
    scored = [e for e in log if e.get("reward") is not None]
    if scored:
        scored.sort(key=lambda e: e["reward"], reverse=True)
        out += ["", "## Top Shorts", ""]
        for e in scored[:5]:
            m = e.get("metrics") or {}
            out.append(f"- {e.get('title') or e['video_id']}: score {e['reward']:.2f}, "
                       f"{m.get('views', 0)} views"
                       + (f", {m['avg_view_pct']:.0f}% watched" if m.get("avg_view_pct") else "")
                       + f" (https://youtube.com/shorts/{e['video_id']})")
    path = os.path.join(_channel_dir(channel_name), "rl_report.md")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
    except Exception as e:
        logging.warning(f"[RL] Could not write report: {e}")
