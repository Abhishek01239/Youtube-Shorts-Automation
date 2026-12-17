"""Writes an original 1-2 minute Roblox-style story with Groq.

The creative rules live in prompt.md (edit that file to change the style).
This module adds the Shorts length limits and the JSON shape the renderer needs.
"""
import json
import os
import random
from pathlib import Path

from groq import Groq

from config import GROQ_API_KEY
from metadata_generator import _available_chat_models, _extract_json

PROMPT_FILE = Path(__file__).parent / "prompt.md"

SETTINGS = ["town", "school", "house", "forest", "obby", "city", "beach",
            "castle", "lab", "cafe", "hospital", "space"]
EMOTIONS = ["neutral", "happy", "sad", "angry", "shocked", "scared", "laughing", "smug"]
HAIR = ["spiky", "long", "cap", "bald", "bun", "messy", "crown", "hood"]

# Random seeds that push every run toward a different premise.
THEMES = [
    "a secret hidden inside a tycoon game", "a friendship tested in an obby race",
    "a mysterious new player at school", "a prank that goes too far",
    "a stolen limited item", "an admin who abuses power", "a fake best friend",
    "a sibling rivalry", "a haunted server at midnight", "a lost pet that is not what it seems",
    "a contest with a huge prize", "a poor noob who becomes rich", "a hacker in the game",
    "a lie that keeps growing", "a hero nobody believes", "a trade that was a scam",
    "a hidden room behind a wall", "a teacher with a secret", "a bully with a reason",
    "a time loop in a server", "a robot friend", "a talent show disaster",
    "a missing friend", "a fake rich kid", "a giant monster that is misunderstood",
    "a dare in a scary house", "an adopted kid finding their real family",
    "a game shutdown countdown", "a cooking competition sabotage",
]
TWISTS = ["the helper was the villain", "the villain was protecting them",
          "it was all a test", "the narrator is not who we think", "two characters are related",
          "the item was fake all along", "the quiet character planned everything",
          "the 'monster' was a friend", "the main character caused the problem",
          "the rival was secretly helping"]
MOODS = ["funny", "emotional", "spooky", "dramatic", "heartwarming", "suspenseful"]


FORMAT_RULES = """
=== FORMAT FOR THIS VIDEO (overrides any length rule above) ===
This is a YouTube SHORT, vertical, 1 to 2 minutes long.
- Total spoken words across ALL lines: between {min_words} and {max_words}.
- 4 to 7 scenes. Each scene has 3 to 8 lines. Every line under 22 words.
- 2 to 4 named characters plus an optional "Narrator". Use the Narrator rarely (max 4 lines).
- The VERY FIRST line is the hook: shocking, mysterious, and under 16 words.
- The final line must be a memorable punchline or emotional moment.
- Characters' names must be fresh and not in this list of recent names: {recent_names}.
- Do NOT reuse any of these recent premises: {recent_premises}.
- Inspiration for this run (use loosely, make it your own): theme "{theme}", mood "{mood}", twist idea "{twist}".

Return ONLY a JSON object, no markdown, in exactly this shape:
{{
  "title": "clickable YouTube title, max 70 characters, with one emoji",
  "concept": "one sentence story concept",
  "premise_summary": "one short sentence used to avoid repeats",
  "characters": [
    {{"name": "Kiro", "gender": "male|female", "age": "kid|teen|adult",
      "personality": "short description",
      "shirt_color": "#RRGGBB", "pants_color": "#RRGGBB", "skin_color": "#RRGGBB",
      "hair": one of {hair}, "hair_color": "#RRGGBB"}}
  ],
  "scenes": [
    {{"setting": one of {settings}, "time": "day|night",
      "characters": ["names of characters visible in this scene, max 4"],
      "lines": [{{"speaker": "Narrator or a character name", "text": "spoken words only, no stage directions",
                  "emotion": one of {emotions}}}]}}
  ],
  "ending": "one sentence describing the ending",
  "thumbnail_text": "2-4 shocking words for the thumbnail",
  "description": "2-3 sentence YouTube description that teases the twist without spoiling it",
  "tags": ["10-15 search tags"],
  "hashtags": ["#roblox", "#robloxstory", "#shorts", "two more"]
}}
"""


def _validate(story, min_words, max_words):
    if not isinstance(story, dict):
        return "not an object"
    chars = story.get("characters") or []
    scenes = story.get("scenes") or []
    if not story.get("title") or not chars or not scenes:
        return "missing title/characters/scenes"
    names = {c.get("name") for c in chars if isinstance(c, dict)}
    words = 0
    for s in scenes:
        for ln in s.get("lines") or []:
            if not (ln.get("text") or "").strip():
                return "empty line"
            spk = ln.get("speaker")
            if spk != "Narrator" and spk not in names:
                return f"unknown speaker {spk!r}"
            words += len(ln["text"].split())
    if words < min_words * 0.8 or words > max_words * 1.25:
        return f"word count {words} outside {min_words}-{max_words}"
    return None


def _normalise(story):
    """Fill in missing fields and clamp values so the renderer never crashes."""
    for c in story["characters"]:
        c.setdefault("gender", "male")
        c.setdefault("age", "teen")
        if c.get("hair") not in HAIR:
            c["hair"] = random.choice(HAIR)
    names = [c["name"] for c in story["characters"]]
    for s in story["scenes"]:
        if s.get("setting") not in SETTINGS:
            s["setting"] = random.choice(SETTINGS)
        if s.get("time") not in ("day", "night"):
            s["time"] = "day"
        visible = [n for n in (s.get("characters") or []) if n in names]
        for ln in s["lines"]:
            if ln["speaker"] in names and ln["speaker"] not in visible:
                visible.append(ln["speaker"])
            if ln.get("emotion") not in EMOTIONS:
                ln["emotion"] = "neutral"
            ln["text"] = ln["text"].strip()
        s["characters"] = visible[:4] or names[:1]
    story["word_count"] = sum(len(l["text"].split()) for s in story["scenes"] for l in s["lines"])
    return story


def write_story(recent_premises=None, recent_names=None, min_words=240, max_words=340):
    """Return a validated story dict. Raises RuntimeError if every model fails."""
    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY is not set")
    client = Groq(api_key=GROQ_API_KEY)
    base = PROMPT_FILE.read_text(encoding="utf-8")
    prompt = base + FORMAT_RULES.format(
        min_words=min_words, max_words=max_words,
        recent_names=", ".join((recent_names or [])[-40:]) or "none",
        recent_premises="; ".join((recent_premises or [])[-15:]) or "none",
        theme=random.choice(THEMES), mood=random.choice(MOODS), twist=random.choice(TWISTS),
        hair=json.dumps(HAIR), settings=json.dumps(SETTINGS), emotions=json.dumps(EMOTIONS),
    )
    last = None
    for model in _available_chat_models(client)[:6]:
        for attempt in range(2):
            try:
                kwargs = dict(model=model, messages=[{"role": "user", "content": prompt}],
                              temperature=0.95, max_tokens=4096)
                if attempt == 0:
                    kwargs["response_format"] = {"type": "json_object"}
                resp = client.chat.completions.create(**kwargs)
                story = _extract_json(resp.choices[0].message.content)
                problem = _validate(story, min_words, max_words)
                if problem is None:
                    story = _normalise(story)
                    print(f"[+] Story written by {model}: {story['title']} ({story['word_count']} words)")
                    return story
                last = problem
                print(f"[-] {model} story rejected: {problem}")
            except Exception as e:
                last = e
                print(f"[-] {model} failed: {e}")
    raise RuntimeError(f"Could not write a story: {last}")


if __name__ == "__main__":
    print(json.dumps(write_story(), indent=2))
