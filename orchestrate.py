#!/usr/bin/env python3
"""WonderTale Kids — Automated YouTube Shorts Orchestrator.

Reads episode prompts from Google Sheets (or synthetic/placeholder inputs),
generates child-safe animated moral stories via Gemini (with deterministic
fallback), renders voice + soundtrack via voice.py, renders 9:16 canvas frames
to MP4 + thumbnail via render.mjs, verifies target YouTube channel ownership,
and publishes to YouTube Data API v3 + series playlist + Google Sheet.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials as UserCredentials
from google.oauth2.service_account import Credentials as ServiceAccountCredentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

ROOT_DIR = Path(__file__).resolve().parent
DATA_DIR = ROOT_DIR / "data"
AUDIO_DIR = ROOT_DIR / "audio"
OUTPUT_DIR = ROOT_DIR / "output"
SCRIPT_PATH = DATA_DIR / "script.json"
LINES_PATH = DATA_DIR / "lines.json"
MIX_PATH = AUDIO_DIR / "mix.m4a"
VIDEO_PATH = OUTPUT_DIR / "short.mp4"
THUMB_PATH = OUTPUT_DIR / "thumbnail.jpg"
PUBLISHED_PATH = ROOT_DIR / "published.json"

DEFAULT_CHANNEL_NAME = "WonderTale Kids"
DEFAULT_SHEET_TAB = "Stories Queue"
DEFAULT_MAX_SHORTS_PER_DAY = 2
SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
YOUTUBE_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
]

VALID_PALETTES = ("sunny_meadow", "starry_night", "cozy_cottage", "magic_woods")
VALID_CHARACTERS = ("fox_cub", "little_bear", "wise_owl", "sunny_bunny", "star_buddy")
VALID_EMOTIONS = ("happy", "curious", "surprised", "determined", "caring")
VALID_ACTIONS = ("bounce_talk", "hop_in", "wave_hello", "peek_wonder", "celebrate")
VALID_SFX = ("CHIME!", "BOING!", "TWINKLE!", "POP!", "")

SHEET_COLUMNS = [
    "Sr. No.",
    "Series",
    "Title",
    "Moral",
    "Characters",
    "Setting",
    "Status",
    "Notes",
    "YouTube_ID",
    "YouTube_URL",
    "Published_At",
]


def log(msg: str) -> None:
    ts = dt.datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [orchestrate] {msg}", flush=True)


def col_index_to_letter(idx: int) -> str:
    """Convert 0-based column index to A1 column letter."""
    result = ""
    n = idx
    while n >= 0:
        result = chr(ord("A") + (n % 26)) + result
        n = (n // 26) - 1
    return result


def load_service_account_credentials() -> ServiceAccountCredentials:
    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if not raw:
        raise RuntimeError("Missing GOOGLE_SERVICE_ACCOUNT_JSON environment variable.")
    if os.path.isfile(raw):
        return ServiceAccountCredentials.from_service_account_file(raw, scopes=SHEETS_SCOPES)
    info = json.loads(raw)
    return ServiceAccountCredentials.from_service_account_info(info, scopes=SHEETS_SCOPES)


def get_sheet_tab_name(sheets_service: Any, spreadsheet_id: str) -> str:
    tab = os.environ.get("SHORTS_SHEET_TAB", "").strip()
    if tab:
        return tab
    meta = sheets_service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
    sheets = meta.get("sheets", [])
    if not sheets:
        raise RuntimeError("Spreadsheet has no sheets/tabs.")
    for sheet in sheets:
        title = sheet["properties"]["title"]
        if title.strip().lower() == DEFAULT_SHEET_TAB.lower():
            return title
    return sheets[0]["properties"]["title"]


def normalize_header(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.strip().lower())


def fetch_sheet_episode(
    sr_no: str | None,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Read Google Sheet and select target episode row + writeback metadata."""
    sheet_id = os.environ.get("SHORTS_SHEET_ID", "").strip()
    if not sheet_id:
        raise RuntimeError("Missing SHORTS_SHEET_ID environment variable.")

    creds = load_service_account_credentials()
    sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)
    tab_name = get_sheet_tab_name(sheets, sheet_id)
    range_name = f"'{tab_name}'!A:Z"

    resp = sheets.spreadsheets().values().get(
        spreadsheetId=sheet_id,
        range=range_name,
    ).execute()
    rows = resp.get("values", [])
    if len(rows) < 2:
        raise RuntimeError(f"Google Sheet tab '{tab_name}' has no episode rows.")

    headers = rows[0]
    header_map: dict[str, int] = {}
    for idx, h in enumerate(headers):
        header_map[normalize_header(str(h))] = idx

    # Build canonical column index lookup with A-K positional fallback.
    col_indices: dict[str, int] = {}
    for pos, col_name in enumerate(SHEET_COLUMNS):
        norm = normalize_header(col_name)
        col_indices[col_name] = header_map.get(norm, pos)

    parsed_rows: list[tuple[int, dict[str, str]]] = []
    for row_offset, raw_row in enumerate(rows[1:], start=2):
        row_dict: dict[str, str] = {}
        for col_name, idx in col_indices.items():
            val = raw_row[idx] if idx < len(raw_row) else ""
            row_dict[col_name] = str(val).strip()
        if any(row_dict.get(k) for k in ("Sr. No.", "Title", "Moral")):
            parsed_rows.append((row_offset, row_dict))

    if not parsed_rows:
        raise RuntimeError("No non-empty episode rows found in Google Sheet.")

    chosen_row_num = -1
    chosen_row: dict[str, str] | None = None

    if sr_no is not None and str(sr_no).strip() != "":
        target = str(sr_no).strip()
        target_int = target.lstrip("0") or "0"
        for row_num, row_data in parsed_rows:
            val = row_data.get("Sr. No.", "").strip()
            val_int = val.lstrip("0") or "0"
            if val == target or (val.isdigit() and target.isdigit() and val_int == target_int):
                chosen_row_num = row_num
                chosen_row = row_data
                break
        if chosen_row is None:
            raise RuntimeError(f"Episode with Sr. No. '{sr_no}' not found in Google Sheet.")
    else:
        preferred_statuses = {"", "pending", "queued", "ready", "todo", "scheduled"}
        skip_statuses = {"published", "done", "skip", "skipped", "archived", "hold"}
        for row_num, row_data in parsed_rows:
            st = row_data.get("Status", "").strip().lower()
            if st in preferred_statuses:
                chosen_row_num = row_num
                chosen_row = row_data
                break
        if chosen_row is None:
            for row_num, row_data in parsed_rows:
                st = row_data.get("Status", "").strip().lower()
                if st not in skip_statuses:
                    chosen_row_num = row_num
                    chosen_row = row_data
                    break
        if chosen_row is None:
            raise RuntimeError("All episodes in Google Sheet are already Published or skipped.")

    sheet_ctx = {
        "service": sheets,
        "spreadsheet_id": sheet_id,
        "tab_name": tab_name,
        "row_num": chosen_row_num,
        "col_indices": col_indices,
    }
    return chosen_row, sheet_ctx


def synthetic_episode(sr_no: str | None = None) -> dict[str, str]:
    """Provide a rich built-in children's moral story episode for synthetic/smoke runs."""
    samples = [
        {
            "Sr. No.": "1",
            "Series": "Meadow Tales",
            "Title": "Pip the Fox and the Golden Acorn",
            "Moral": "Sharing kindness brings more joy than keeping everything for yourself",
            "Characters": "fox_cub, sunny_bunny, wise_owl",
            "Setting": "sunny_meadow",
            "Status": "Pending",
            "Notes": "Warm morning adventure about sharing snacks after a windy picnic.",
            "YouTube_ID": "",
            "YouTube_URL": "",
            "Published_At": "",
        },
        {
            "Sr. No.": "2",
            "Series": "Starlight Friends",
            "Title": "Barnaby Bear and the Missing Twinkle",
            "Moral": "Even small helpers can make a big bright difference",
            "Characters": "little_bear, star_buddy, wise_owl",
            "Setting": "starry_night",
            "Status": "Pending",
            "Notes": "Cozy bedtime mystery helping a sleepy little star find its sparkle.",
            "YouTube_ID": "",
            "YouTube_URL": "",
            "Published_At": "",
        },
        {
            "Sr. No.": "3",
            "Series": "Magic Woods",
            "Title": "Clover Bunny and the Patient Seed",
            "Moral": "Patience and steady care help wonderful things grow",
            "Characters": "sunny_bunny, little_bear, star_buddy",
            "Setting": "magic_woods",
            "Status": "Pending",
            "Notes": "A curious bunny learns not to rush a magical glowing sprout.",
            "YouTube_ID": "",
            "YouTube_URL": "",
            "Published_At": "",
        },
    ]
    if sr_no:
        for item in samples:
            if item["Sr. No."] == str(sr_no).strip():
                return item
        chosen = dict(samples[0])
        chosen["Sr. No."] = str(sr_no).strip()
        return chosen
    return samples[0]


def normalize_palette(value: str | None, fallback_setting: str = "") -> str:
    text = f"{value or ''} {fallback_setting}".strip().lower()
    if value in VALID_PALETTES:
        return value
    if any(k in text for k in ("night", "star", "moon", "bedtime", "sleep")):
        return "starry_night"
    if any(k in text for k in ("cottage", "home", "house", "cabin", "bakery", "cozy")):
        return "cozy_cottage"
    if any(k in text for k in ("wood", "forest", "magic", "mushroom", "enchant")):
        return "magic_woods"
    return "sunny_meadow"


def normalize_character(value: str | None, default: str = "fox_cub") -> str:
    if not value:
        return default
    raw = value.strip().lower().replace("-", "_").replace(" ", "_")
    if raw in VALID_CHARACTERS:
        return raw
    if "fox" in raw or "pip" in raw:
        return "fox_cub"
    if "bear" in raw or "barnaby" in raw or "cub" in raw:
        return "little_bear"
    if "owl" in raw or "hoots" in raw:
        return "wise_owl"
    if "bunny" in raw or "rabbit" in raw or "clover" in raw:
        return "sunny_bunny"
    if "star" in raw or "twinkle" in raw or "spark" in raw:
        return "star_buddy"
    return default


def normalize_emotion(value: str | None) -> str:
    raw = (value or "").strip().lower()
    if raw in VALID_EMOTIONS:
        return raw
    aliases = {
        "joyful": "happy",
        "cheerful": "happy",
        "excited": "happy",
        "wonder": "curious",
        "thinking": "curious",
        "amazed": "surprised",
        "shocked": "surprised",
        "brave": "determined",
        "focused": "determined",
        "kind": "caring",
        "gentle": "caring",
        "warm": "caring",
    }
    return aliases.get(raw, "happy")


def normalize_action(value: str | None) -> str:
    raw = (value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if raw in VALID_ACTIONS:
        return raw
    aliases = {
        "bounce": "bounce_talk",
        "talk": "bounce_talk",
        "hop": "hop_in",
        "jump": "hop_in",
        "wave": "wave_hello",
        "hello": "wave_hello",
        "peek": "peek_wonder",
        "wonder": "peek_wonder",
        "cheer": "celebrate",
        "dance": "celebrate",
    }
    return aliases.get(raw, "bounce_talk")


def normalize_sfx(value: str | None) -> str:
    raw = (value or "").strip().upper()
    if not raw or raw in ("NONE", "NULL"):
        return ""
    if not raw.endswith("!"):
        raw = f"{raw}!"
    return raw if raw in VALID_SFX else ""


def normalize_caption_badge(value: str | None, fallback: str = "STORY TIME") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9\s'!]", "", (value or "")).strip().upper()
    words = [w for w in cleaned.split() if w]
    if len(words) < 2:
        words = fallback.upper().split()
    return " ".join(words[:5])


def clean_narration(text: str) -> str:
    cleaned = re.sub(r"\*+[^*]*\*+", "", text)
    cleaned = re.sub(r"\[[^\]]*\]", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def enforce_word_budget(scenes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep narration punchy (~10-12 words max per scene, ~85-115 total words)."""
    for idx, scene in enumerate(scenes):
        words = clean_narration(scene["narration"]).split()
        if len(words) > 13:
            trimmed = words[:12]
            last = trimmed[-1].rstrip(",;:")
            if last and last[-1] not in ".!?":
                last += "."
            trimmed[-1] = last
            scene["narration"] = " ".join(trimmed)
        else:
            scene["narration"] = " ".join(words)
        scene["sceneIndex"] = idx
    return scenes


def parse_characters_list(raw_chars: str) -> list[str]:
    if not raw_chars.strip():
        return ["fox_cub", "sunny_bunny", "wise_owl"]
    parts = [p.strip() for p in re.split(r"[,;/]+", raw_chars) if p.strip()]
    mapped: list[str] = []
    for p in parts:
        c = normalize_character(p, default="")
        if c and c not in mapped:
            mapped.append(c)
    if not mapped:
        mapped = ["fox_cub", "sunny_bunny", "wise_owl"]
    while len(mapped) < 2:
        for fallback in VALID_CHARACTERS:
            if fallback not in mapped:
                mapped.append(fallback)
                break
    return mapped


def build_deterministic_story(episode: dict[str, str]) -> dict[str, Any]:
    """Deterministic child-safe 8-scene moral story generator (~95-105 words)."""
    title = episode.get("Title") or "Pip the Fox and the Golden Acorn"
    moral = episode.get("Moral") or "Sharing kindness makes every adventure brighter for everyone"
    series = episode.get("Series") or "WonderTale Classics"
    setting_raw = episode.get("Setting") or "sunny_meadow"
    palette = normalize_palette(setting_raw, title)
    chars = parse_characters_list(episode.get("Characters", ""))

    hero = chars[0]
    friend = chars[1]
    mentor = chars[2] if len(chars) > 2 else "wise_owl"

    hero_names = {
        "fox_cub": "Pip the little fox",
        "little_bear": "Barnaby Bear",
        "wise_owl": "Ollie the wise owl",
        "sunny_bunny": "Clover Bunny",
        "star_buddy": "Twinkle the little star",
    }
    friend_names = {
        "fox_cub": "Pip Fox",
        "little_bear": "Barnaby",
        "wise_owl": "Wise Owl",
        "sunny_bunny": "Clover Bunny",
        "star_buddy": "Star Buddy",
    }

    h_name = hero_names.get(hero, "Pip")
    f_name = friend_names.get(friend, "Clover")
    m_name = friend_names.get(mentor, "Wise Owl")
    place_phrases = {
        "sunny_meadow": "the sunny meadow",
        "starry_night": "the starry hill",
        "cozy_cottage": "the acorn cottage",
        "magic_woods": "the magic woods",
    }
    place = place_phrases.get(palette, "the sunny meadow")
    opening_time = {
        "sunny_meadow": "One sunny morning",
        "starry_night": "One starry evening",
        "cozy_cottage": "One cozy afternoon",
        "magic_woods": "One magical morning",
    }.get(palette, "One sunny morning")

    short_moral = " ".join(moral.strip().rstrip(".").split()[:9])
    if not short_moral:
        short_moral = "kindness shared with friends multiplies every smile"

    scenes = [
        {
            "sceneIndex": 0,
            "narration": f"{opening_time} in {place}, {h_name} waved hello!",
            "character_key": hero,
            "emotion": "happy",
            "action_preset": "wave_hello",
            "bg_setting": palette,
            "caption_badge": "MEET OUR HERO",
            "sfx_cue": "POP!",
        },
        {
            "sceneIndex": 1,
            "narration": "Something bright and golden sparkled beneath the soft green leaves.",
            "character_key": hero,
            "emotion": "curious",
            "action_preset": "peek_wonder",
            "bg_setting": palette,
            "caption_badge": "A SHINY SURPRISE",
            "sfx_cue": "TWINKLE!",
        },
        {
            "sceneIndex": 2,
            "narration": f"Just then, {f_name} hopped closer with a worried little sigh.",
            "character_key": friend,
            "emotion": "curious",
            "action_preset": "hop_in",
            "bg_setting": palette,
            "caption_badge": "A FRIEND ARRIVES",
            "sfx_cue": "BOING!",
        },
        {
            "sceneIndex": 3,
            "narration": "Both friends needed the treasure, yet there was only one.",
            "character_key": hero,
            "emotion": "surprised",
            "action_preset": "bounce_talk",
            "bg_setting": palette,
            "caption_badge": "A BIG QUESTION",
            "sfx_cue": "",
        },
        {
            "sceneIndex": 4,
            "narration": f"Gentle {m_name} smiled warmly and shared a wise, caring thought.",
            "character_key": mentor,
            "emotion": "caring",
            "action_preset": "bounce_talk",
            "bg_setting": "cozy_cottage" if palette == "sunny_meadow" else palette,
            "caption_badge": "WISE ADVICE",
            "sfx_cue": "CHIME!",
        },
        {
            "sceneIndex": 5,
            "narration": f"With a bright smile, {h_name} chose to share it fairly.",
            "character_key": hero,
            "emotion": "determined",
            "action_preset": "bounce_talk",
            "bg_setting": palette,
            "caption_badge": "A KIND CHOICE",
            "sfx_cue": "",
        },
        {
            "sceneIndex": 6,
            "narration": f"Soon both friends laughed as golden sparkles danced across {place}!",
            "character_key": friend,
            "emotion": "happy",
            "action_preset": "celebrate",
            "bg_setting": palette,
            "caption_badge": "JOY TOGETHER",
            "sfx_cue": "TWINKLE!",
        },
        {
            "sceneIndex": 7,
            "narration": f"Remember, friend: {short_moral.lower()}.",
            "character_key": hero,
            "emotion": "caring",
            "action_preset": "celebrate",
            "bg_setting": palette,
            "caption_badge": "HEART LESSON",
            "sfx_cue": "CHIME!",
        },
    ]

    scenes = enforce_word_budget(scenes)
    yt_title = f"{title} | Kids Moral Story #Shorts"
    if len(yt_title) > 100:
        yt_title = f"{title[:82].rstrip()} #Shorts"

    yt_desc = (
        f"{title} — An animated WonderTale Kids moral story from our {series} collection!\n\n"
        f"Today's Moral: {moral}\n\n"
        "Subscribe to WonderTale Kids (@WonderTaleKidsShorts) for gentle, uplifting bedtime and "
        "moral stories every day.\n\n"
        "#WonderTaleKids #KidsStories #MoralStories #BedtimeStories #AnimatedShorts #Shorts"
    )
    tags = [
        "WonderTale Kids",
        "kids moral stories",
        "animated kids stories",
        "bedtime stories for kids",
        "moral story for children",
        "kids youtube shorts",
        series,
        "Shorts",
    ]
    return {
        "sr_no": episode.get("Sr. No.", ""),
        "series": series,
        "title": title,
        "moral": moral,
        "theme_palette": palette,
        "scenes": scenes,
        "youtube_title": yt_title,
        "youtube_description": yt_desc,
        "tags": tags,
        "generator": "deterministic_fallback",
    }


def validate_and_normalize_story(
    raw_story: dict[str, Any],
    episode: dict[str, str],
    generator_name: str,
) -> dict[str, Any]:
    """Validate LLM story JSON and clamp into strict schema requirements."""
    if not isinstance(raw_story, dict):
        raise ValueError("Story payload is not a JSON object.")

    raw_scenes = raw_story.get("scenes")
    if not isinstance(raw_scenes, list) or len(raw_scenes) < 5:
        raise ValueError("Story must contain at least 5 scenes to normalize.")

    title = str(raw_story.get("title") or episode.get("Title") or "A Kind Little Story").strip()
    moral = str(raw_story.get("moral") or episode.get("Moral") or "Kindness makes every day brighter").strip()
    series = episode.get("Series") or "WonderTale Classics"
    palette = normalize_palette(raw_story.get("theme_palette"), episode.get("Setting", ""))

    normalized_scenes: list[dict[str, Any]] = []
    for idx, sc in enumerate(raw_scenes[:9]):
        if not isinstance(sc, dict):
            continue
        narration = clean_narration(str(sc.get("narration", "")))
        if not narration:
            continue
        normalized_scenes.append(
            {
                "sceneIndex": len(normalized_scenes),
                "narration": narration,
                "character_key": normalize_character(sc.get("character_key")),
                "emotion": normalize_emotion(sc.get("emotion")),
                "action_preset": normalize_action(sc.get("action_preset")),
                "bg_setting": normalize_palette(sc.get("bg_setting"), palette),
                "caption_badge": normalize_caption_badge(sc.get("caption_badge"), "STORY BEAT"),
                "sfx_cue": normalize_sfx(sc.get("sfx_cue")),
            }
        )

    # Ensure strictly 7-9 scenes.
    if len(normalized_scenes) < 7:
        raise ValueError(f"Normalized scene count {len(normalized_scenes)} below minimum 7.")

    normalized_scenes = enforce_word_budget(normalized_scenes)
    total_words = sum(len(s["narration"].split()) for s in normalized_scenes)
    if total_words < 55 or total_words > 145:
        raise ValueError(f"Story total word count {total_words} outside safe target range.")

    yt_title = str(raw_story.get("youtube_title") or f"{title} | Moral Story #Shorts").strip()
    if "#shorts" not in yt_title.lower() and len(yt_title) <= 92:
        yt_title = f"{yt_title} #Shorts"
    yt_title = yt_title[:100].strip()

    yt_desc = str(raw_story.get("youtube_description") or "").strip()
    if not yt_desc:
        yt_desc = (
            f"{title}\n\nMoral: {moral}\n\n"
            "WonderTale Kids (@WonderTaleKidsShorts) — Uplifting animated moral stories.\n"
            "#WonderTaleKids #MoralStories #KidsStories #Shorts"
        )
    yt_desc = yt_desc[:4900]

    raw_tags = raw_story.get("tags") or []
    tags: list[str] = []
    total_tag_chars = 0
    if isinstance(raw_tags, list):
        for t in raw_tags:
            tag = str(t).strip()
            if tag and tag not in tags and total_tag_chars + len(tag) + 2 < 460:
                tags.append(tag)
                total_tag_chars += len(tag) + 2
    if not tags:
        tags = ["WonderTale Kids", "kids moral stories", "animated kids stories", "Shorts"]

    return {
        "sr_no": episode.get("Sr. No.", ""),
        "series": series,
        "title": title,
        "moral": moral,
        "theme_palette": palette,
        "scenes": normalized_scenes,
        "youtube_title": yt_title,
        "youtube_description": yt_desc,
        "tags": tags,
        "generator": generator_name,
    }


def generate_story_with_gemini(episode: dict[str, str]) -> dict[str, Any]:
    """Generate story using google-genai (gemini-2.5-flash -> gemini-2.5-flash-lite -> fallback)."""
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        log("No GEMINI_API_KEY set; using deterministic story builder.")
        return build_deterministic_story(episode)

    try:
        from google import genai
        from google.genai import types
    except Exception as exc:
        log(f"google-genai import failed ({exc}); using deterministic story builder.")
        return build_deterministic_story(episode)

    client = genai.Client(api_key=api_key)
    prompt = f"""
You are the head children's storybook writer for the US English YouTube Shorts channel "WonderTale Kids" (@WonderTaleKidsShorts).
Write a warm, gentle, joyful, 100% child-safe animated moral story script suitable for a 36-46 second YouTube Short.

Episode Brief:
- Series: {episode.get('Series', 'WonderTale Classics')}
- Title: {episode.get('Title', '')}
- Moral: {episode.get('Moral', '')}
- Suggested Characters: {episode.get('Characters', '')}
- Suggested Setting: {episode.get('Setting', '')}
- Notes: {episode.get('Notes', '')}

STRICT STORY & JSON RULES:
1. Return ONLY valid JSON with exact top-level keys:
   "title", "moral", "theme_palette", "scenes", "youtube_title", "youtube_description", "tags"
2. "theme_palette" MUST be one of:
   "sunny_meadow", "starry_night", "cozy_cottage", "magic_woods"
3. "scenes" MUST contain 7 to 9 scenes (prefer 8 scenes).
4. Total spoken words across all scenes MUST be between 85 and 115 words.
   Each individual scene "narration" MUST be 8 to 12 words max (spoken narration only, no stage directions, no asterisks, no emojis).
5. Each scene object MUST contain exact keys:
   - "sceneIndex": integer starting at 0
   - "narration": string (8-12 words)
   - "character_key": one of "fox_cub", "little_bear", "wise_owl", "sunny_bunny", "star_buddy"
   - "emotion": one of "happy", "curious", "surprised", "determined", "caring"
   - "action_preset": one of "bounce_talk", "hop_in", "wave_hello", "peek_wonder", "celebrate"
   - "bg_setting": one of "sunny_meadow", "starry_night", "cozy_cottage", "magic_woods"
   - "caption_badge": 2 to 5 UPPERCASE words summarizing the beat
   - "sfx_cue": one of "CHIME!", "BOING!", "TWINKLE!", "POP!", or "" (use 3-4 cues at fun twists/climax)
6. "youtube_title" <= 95 chars with #Shorts; "youtube_description" warm family-friendly summary + moral + hashtags; "tags" array of 6-10 clean tags.
""".strip()

    for model_name in ("gemini-2.5-flash", "gemini-2.5-flash-lite"):
        try:
            log(f"Generating story script with {model_name}...")
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=0.75,
                    response_mime_type="application/json",
                ),
            )
            raw_text = (response.text or "").strip()
            # Strip markdown code fences if present
            raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.MULTILINE)
            parsed = json.loads(raw_text)
            story = validate_and_normalize_story(parsed, episode, model_name)
            total_w = sum(len(s["narration"].split()) for s in story["scenes"])
            log(f"Gemini ({model_name}) generated {len(story['scenes'])} scenes ({total_w} words).")
            return story
        except Exception as exc:
            log(f"Gemini model {model_name} failed ({exc}); trying next fallback.")

    log("All Gemini models unavailable; falling back to deterministic story builder.")
    return build_deterministic_story(episode)


def run_subprocess(cmd: list[str], label: str) -> None:
    log(f"Running {label}: {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=str(ROOT_DIR))
    if proc.returncode != 0:
        raise RuntimeError(f"{label} failed with exit code {proc.returncode}")


def ffprobe_media(path: Path) -> dict[str, Any]:
    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return json.loads(proc.stdout)


def validate_outputs() -> dict[str, Any]:
    """Validate rendered output/short.mp4 and output/thumbnail.jpg."""
    if not VIDEO_PATH.is_file() or VIDEO_PATH.stat().st_size < 50_000:
        raise RuntimeError(f"Invalid or missing rendered video: {VIDEO_PATH}")
    if not THUMB_PATH.is_file() or THUMB_PATH.stat().st_size < 10_000:
        raise RuntimeError(f"Invalid or missing thumbnail: {THUMB_PATH}")

    with open(THUMB_PATH, "rb") as f:
        magic = f.read(3)
    if magic[:2] != b"\xff\xd8":
        raise RuntimeError(f"Thumbnail {THUMB_PATH} is not a valid JPEG file.")

    video_info = ffprobe_media(VIDEO_PATH)
    streams = video_info.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not v_stream or not a_stream:
        raise RuntimeError("output/short.mp4 must contain both video and audio streams.")

    width = int(v_stream.get("width", 0))
    height = int(v_stream.get("height", 0))
    if (width, height) != (1080, 1920):
        raise RuntimeError(f"Expected 1080x1920 video, got {width}x{height}.")

    duration = float(video_info.get("format", {}).get("duration", 0.0))
    if duration < 30.0 or duration > 50.0:
        raise RuntimeError(f"Video duration {duration:.2f}s outside expected Shorts range (30-50s).")

    thumb_info = ffprobe_media(THUMB_PATH)
    t_stream = next((s for s in thumb_info.get("streams", []) if s.get("codec_type") == "video"), None)
    if not t_stream:
        raise RuntimeError("Unable to probe thumbnail image stream.")

    summary = {
        "video_bytes": VIDEO_PATH.stat().st_size,
        "thumb_bytes": THUMB_PATH.stat().st_size,
        "resolution": f"{width}x{height}",
        "duration_sec": round(duration, 2),
        "video_codec": v_stream.get("codec_name"),
        "audio_codec": a_stream.get("codec_name"),
        "thumb_resolution": f"{t_stream.get('width')}x{t_stream.get('height')}",
    }
    log(f"Validated outputs: {json.dumps(summary)}")
    return summary


def build_youtube_client() -> Any:
    client_id = os.environ.get("YOUTUBE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("YOUTUBE_CLIENT_SECRET", "").strip()
    refresh_token = os.environ.get("YOUTUBE_REFRESH_TOKEN", "").strip()
    if not (client_id and client_secret and refresh_token):
        raise RuntimeError(
            "Missing YouTube OAuth env vars (YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, YOUTUBE_REFRESH_TOKEN)."
        )
    creds = UserCredentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=YOUTUBE_SCOPES,
    )
    creds.refresh(Request())
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def verify_youtube_channel(youtube: Any, expected_name: str) -> str:
    resp = youtube.channels().list(part="snippet", mine=True).execute()
    items = resp.get("items", [])
    if not items:
        raise RuntimeError("Authenticated Google account has no YouTube channel.")
    actual_name = items[0]["snippet"]["title"].strip()
    if actual_name != expected_name.strip():
        raise RuntimeError(
            f"Channel mismatch! Expected '{expected_name}', but authenticated channel is '{actual_name}'."
        )
    log(f"Verified YouTube channel: '{actual_name}'")
    return actual_name


def upload_video_with_retry(
    youtube: Any,
    script: dict[str, Any],
    privacy_status: str,
) -> str:
    body = {
        "snippet": {
            "title": script["youtube_title"][:100],
            "description": script["youtube_description"][:5000],
            "tags": script["tags"],
            "categoryId": "1",
            "defaultLanguage": "en",
            "defaultAudioLanguage": "en-US",
        },
        "status": {
            "privacyStatus": privacy_status,
            "selfDeclaredMadeForKids": True,
        },
    }
    media = MediaFileUpload(
        str(VIDEO_PATH),
        mimetype="video/mp4",
        chunksize=4 * 1024 * 1024,
        resumable=True,
    )
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    retries = 0
    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                log(f"YouTube upload progress: {int(status.progress() * 100)}%")
        except HttpError as exc:
            if exc.resp.status in (500, 502, 503, 504) and retries < 5:
                retries += 1
                time.sleep(2 ** retries)
                continue
            raise
    video_id = response["id"]
    log(f"Uploaded video ID: {video_id}")
    return video_id


def upload_custom_thumbnail(youtube: Any, video_id: str) -> None:
    media = MediaFileUpload(str(THUMB_PATH), mimetype="image/jpeg")
    try:
        youtube.thumbnails().set(videoId=video_id, media_body=media).execute()
        log(f"Uploaded custom thumbnail for {video_id}")
    except HttpError as exc:
        log(f"Warning: custom thumbnail upload failed (status={exc.resp.status}): {exc}")


def find_or_create_series_playlist(
    youtube: Any,
    series_name: str,
    privacy_status: str,
) -> tuple[str, str]:
    clean_series = (series_name or "WonderTale Classics").strip()
    playlist_title = f"{clean_series} — Kids Moral Stories"

    page_token: str | None = None
    while True:
        resp = youtube.playlists().list(
            part="snippet",
            mine=True,
            maxResults=50,
            pageToken=page_token,
        ).execute()
        for item in resp.get("items", []):
            if item.get("snippet", {}).get("title", "").strip() == playlist_title:
                return item["id"], playlist_title
        page_token = resp.get("nextPageToken")
        if not page_token:
            break

    created = youtube.playlists().insert(
        part="snippet,status",
        body={
            "snippet": {
                "title": playlist_title,
                "description": (
                    f"Animated children's moral stories from '{clean_series}' "
                    "on WonderTale Kids (@WonderTaleKidsShorts)."
                ),
                "defaultLanguage": "en",
            },
            "status": {
                "privacyStatus": privacy_status if privacy_status in ("public", "unlisted") else "public",
            },
        },
    ).execute()
    playlist_id = created["id"]
    log(f"Created playlist '{playlist_title}' ({playlist_id})")
    return playlist_id, playlist_title


def add_video_to_playlist(youtube: Any, playlist_id: str, video_id: str) -> None:
    youtube.playlistItems().insert(
        part="snippet",
        body={
            "snippet": {
                "playlistId": playlist_id,
                "resourceId": {
                    "kind": "youtube#video",
                    "videoId": video_id,
                },
            }
        },
    ).execute()
    log(f"Inserted video {video_id} into playlist {playlist_id}")


def update_google_sheet_published(
    sheet_ctx: dict[str, Any],
    video_id: str,
    video_url: str,
    published_at: str,
) -> None:
    sheets = sheet_ctx["service"]
    spreadsheet_id = sheet_ctx["spreadsheet_id"]
    tab_name = sheet_ctx["tab_name"]
    row_num = sheet_ctx["row_num"]
    cols = sheet_ctx["col_indices"]

    updates = {
        "Status": "Published",
        "YouTube_ID": video_id,
        "YouTube_URL": video_url,
        "Published_At": published_at,
    }
    data_payload = []
    for col_name, val in updates.items():
        col_letter = col_index_to_letter(cols[col_name])
        data_payload.append(
            {
                "range": f"'{tab_name}'!{col_letter}{row_num}",
                "values": [[val]],
            }
        )

    sheets.spreadsheets().values().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={"valueInputOption": "USER_ENTERED", "data": data_payload},
    ).execute()
    log(f"Updated Google Sheet row {row_num} as Published.")


def count_published_today() -> int:
    """Count entries in published.json published on the current UTC date."""
    if not PUBLISHED_PATH.is_file():
        return 0
    try:
        records = json.loads(PUBLISHED_PATH.read_text(encoding="utf-8"))
        if not isinstance(records, list):
            return 0
    except json.JSONDecodeError:
        return 0
    today_prefix = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    return sum(
        1
        for rec in records
        if isinstance(rec, dict) and str(rec.get("published_at", "")).startswith(today_prefix)
    )


def append_published_record(record: dict[str, Any]) -> None:
    existing: list[dict[str, Any]] = []
    if PUBLISHED_PATH.is_file():
        try:
            loaded = json.loads(PUBLISHED_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                existing = loaded
        except json.JSONDecodeError:
            existing = []
    existing.append(record)
    PUBLISHED_PATH.write_text(json.dumps(existing, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log(f"Appended published record to {PUBLISHED_PATH.name}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="WonderTale Kids YouTube Shorts orchestrator")
    parser.add_argument("--sr-no", default=None, help="Specific episode Sr. No. to process")
    parser.add_argument("--dry-run", action="store_true", help="Render & validate without uploading")
    parser.add_argument(
        "--synthetic",
        action="store_true",
        help="Use synthetic episode & deterministic story (implies no live upload/sheet write)",
    )
    parser.add_argument(
        "--allow-placeholder",
        action="store_true",
        help="Allow placeholder episode/fallback if Google Sheets credentials are unavailable",
    )
    parser.add_argument(
        "--offline-smoke",
        action="store_true",
        help="Full offline smoke test (synthetic story + synthetic FFmpeg audio + render + validation)",
    )
    parser.add_argument(
        "--privacy-status",
        choices=["public", "unlisted", "private"],
        default=os.environ.get("PRIVACY_STATUS") or os.environ.get("YOUTUBE_PRIVACY_STATUS") or "public",
        help="YouTube upload privacy status (private skips upload like dry-run)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    offline_smoke = bool(args.offline_smoke)
    use_synthetic = bool(args.synthetic or offline_smoke)
    dry_run = bool(args.dry_run or use_synthetic)
    privacy_status = args.privacy_status.strip().lower()

    max_per_day_raw = os.environ.get("MAX_SHORTS_PER_DAY", str(DEFAULT_MAX_SHORTS_PER_DAY)).strip()
    max_per_day = int(max_per_day_raw) if max_per_day_raw.isdigit() else DEFAULT_MAX_SHORTS_PER_DAY
    if not dry_run and privacy_status != "private" and not args.sr_no and max_per_day > 0:
        published_today = count_published_today()
        if published_today >= max_per_day:
            log(f"Daily cap reached ({published_today}/{max_per_day} published today UTC); skipping run.")
            return 0

    sheet_ctx: dict[str, Any] | None = None
    if use_synthetic:
        episode = synthetic_episode(args.sr_no)
        log(f"Loaded synthetic episode Sr. No. {episode.get('Sr. No.')}: {episode.get('Title')}")
    else:
        try:
            episode, sheet_ctx = fetch_sheet_episode(args.sr_no)
            log(f"Loaded Sheet episode Sr. No. {episode.get('Sr. No.')}: {episode.get('Title')}")
        except Exception as exc:
            if args.allow_placeholder:
                log(f"Google Sheets unavailable ({exc}); --allow-placeholder active, using synthetic episode.")
                episode = synthetic_episode(args.sr_no)
                dry_run = True
            else:
                raise

    if use_synthetic:
        story = build_deterministic_story(episode)
    else:
        story = generate_story_with_gemini(episode)

    SCRIPT_PATH.write_text(json.dumps(story, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log(f"Wrote story script to {SCRIPT_PATH}")

    voice_cmd = [sys.executable, str(ROOT_DIR / "voice.py"), "--script", str(SCRIPT_PATH)]
    if offline_smoke:
        voice_cmd.append("--synthetic")
    run_subprocess(voice_cmd, "voice.py")

    if not LINES_PATH.is_file() or not MIX_PATH.is_file():
        raise RuntimeError("voice.py did not produce expected data/lines.json and audio/mix.m4a")

    run_subprocess(["node", str(ROOT_DIR / "render.mjs")], "render.mjs")
    validate_outputs()

    if dry_run or privacy_status == "private":
        reason = "offline-smoke" if offline_smoke else ("synthetic" if args.synthetic else ("dry-run" if args.dry_run else "privacy_status=private"))
        log(f"Skipping YouTube upload & Sheet update ({reason}). Artifacts ready in output/.")
        return 0

    expected_channel = os.environ.get("EXPECTED_CHANNEL_NAME", DEFAULT_CHANNEL_NAME).strip() or DEFAULT_CHANNEL_NAME
    youtube = build_youtube_client()
    verify_youtube_channel(youtube, expected_channel)

    video_id = upload_video_with_retry(youtube, story, privacy_status)
    upload_custom_thumbnail(youtube, video_id)

    playlist_id, playlist_title = find_or_create_series_playlist(
        youtube,
        story.get("series", "WonderTale Classics"),
        privacy_status,
    )
    add_video_to_playlist(youtube, playlist_id, video_id)

    video_url = f"https://www.youtube.com/shorts/{video_id}"
    published_at = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    if sheet_ctx is not None:
        update_google_sheet_published(sheet_ctx, video_id, video_url, published_at)

    append_published_record(
        {
            "sr_no": story.get("sr_no", ""),
            "series": story.get("series", ""),
            "title": story.get("title", ""),
            "moral": story.get("moral", ""),
            "youtube_id": video_id,
            "youtube_url": video_url,
            "playlist_id": playlist_id,
            "playlist_title": playlist_title,
            "privacy_status": privacy_status,
            "published_at": published_at,
        }
    )
    log(f"Success! Published Short: {video_url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
