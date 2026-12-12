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
MANIFEST_PATH = DATA_DIR / "assets_manifest.json"
NARRATION_PATH = AUDIO_DIR / "narration.wav"
MIX_PATH = AUDIO_DIR / "mix.m4a"
VIDEO_PATH = OUTPUT_DIR / "short.mp4"
THUMB_PATH = OUTPUT_DIR / "thumbnail.jpg"
PUBLISHED_PATH = ROOT_DIR / "published.json"
SHOTS_SCRIPT_PATH = ROOT_DIR / "scripts" / "generate_storybook_shots.py"

DEFAULT_CHANNEL_NAME = "WonderTale Kids"
DEFAULT_SHEET_TAB = "Stories Queue"
DEFAULT_MAX_SHORTS_PER_DAY = 2
DEFAULT_GEMINI_MODELS = (
    "gemini-3.8-flash",
    "gemini-2.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-pro-preview",
)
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

FORBIDDEN_SLOW_OPENERS = (
    "once upon a time",
    "one sunny morning",
    "one starry evening",
    "one cozy afternoon",
    "one magical morning",
    "one day",
    "in a faraway",
    "long ago",
    "welcome to",
    "hello everyone",
    "meet ",
)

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


def is_truthy(val: str | None) -> bool:
    return str(val or "").strip().lower() in {"1", "true", "yes", "y", "on"}


def normalize_sr_no(sr_no: Any) -> str:
    raw = str(sr_no or "").strip()
    if not raw:
        return ""
    if raw.isdigit():
        return raw.lstrip("0") or "0"
    return raw


def normalize_story_title(title: Any) -> str:
    raw = str(title or "").strip()
    if not raw:
        return ""
    raw = re.sub(r"\|.*$", "", raw)
    raw = re.sub(r"#shorts\b", "", raw, flags=re.IGNORECASE)
    return re.sub(r"[^a-z0-9]+", " ", raw.lower()).strip()


def load_published_records() -> list[dict[str, Any]]:
    if not PUBLISHED_PATH.is_file():
        return []
    try:
        loaded = json.loads(PUBLISHED_PATH.read_text(encoding="utf-8"))
        if isinstance(loaded, list):
            return [r for r in loaded if isinstance(r, dict)]
        if isinstance(loaded, dict):
            items = loaded.get("published") or loaded.get("episodes") or loaded.get("videos") or []
            if isinstance(items, list):
                return [r for r in items if isinstance(r, dict)]
    except json.JSONDecodeError:
        return []
    return []


def find_duplicate_published(
    sr_no: Any,
    title: Any,
    records: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Return matching published record if sr_no OR normalized title already exists in published.json."""
    recs = records if records is not None else load_published_records()
    target_sr = normalize_sr_no(sr_no)
    target_title = normalize_story_title(title)

    for rec in recs:
        rec_sr = normalize_sr_no(rec.get("sr_no"))
        if target_sr and rec_sr and target_sr == rec_sr:
            return rec
        if target_title:
            for key in ("title", "sheet_title", "youtube_title"):
                if target_title == normalize_story_title(rec.get(key)):
                    return rec
    return None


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
        published_records = load_published_records()
        preferred_statuses = {"", "pending", "queued", "ready", "todo", "scheduled"}
        skip_statuses = {"published", "done", "skip", "skipped", "archived", "hold"}
        for row_num, row_data in parsed_rows:
            st = row_data.get("Status", "").strip().lower()
            if st in preferred_statuses:
                dup = find_duplicate_published(row_data.get("Sr. No."), row_data.get("Title"), published_records)
                if dup is not None:
                    log(
                        f"[DUPLICATE GUARD] Skipping sheet row {row_num} "
                        f"(Sr. No.={row_data.get('Sr. No.')}, Title={row_data.get('Title')!r}) — "
                        f"already recorded in published.json (yt={dup.get('youtube_id', '')})."
                    )
                    continue
                chosen_row_num = row_num
                chosen_row = row_data
                break
        if chosen_row is None:
            for row_num, row_data in parsed_rows:
                st = row_data.get("Status", "").strip().lower()
                if st not in skip_statuses:
                    dup = find_duplicate_published(row_data.get("Sr. No."), row_data.get("Title"), published_records)
                    if dup is not None:
                        log(
                            f"[DUPLICATE GUARD] Skipping sheet row {row_num} "
                            f"(Sr. No.={row_data.get('Sr. No.')}, Title={row_data.get('Title')!r}) — "
                            f"already recorded in published.json (yt={dup.get('youtube_id', '')})."
                        )
                        continue
                    chosen_row_num = row_num
                    chosen_row = row_data
                    break
        if chosen_row is None:
            raise RuntimeError("All unpublished episodes in Google Sheet are already Published or skipped.")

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


def has_slow_opener(text: str) -> bool:
    low = clean_narration(text).lower().lstrip("\"'` ")
    return any(low.startswith(op) for op in FORBIDDEN_SLOW_OPENERS)


def format_youtube_title(raw_title: str, fallback_title: str) -> str:
    """Return a punchy curiosity-driven YouTube title strictly under 65 chars."""
    candidate = str(raw_title or "").strip()
    candidate = re.sub(r"\s*\|\s*kids\s+moral\s+story.*$", "", candidate, flags=re.IGNORECASE)
    candidate = re.sub(r"\s*\|\s*moral\s+story.*$", "", candidate, flags=re.IGNORECASE)
    candidate = re.sub(r"\s*#shorts\b", "", candidate, flags=re.IGNORECASE)
    candidate = re.sub(r"\s+", " ", candidate).strip(" |:-")
    if not candidate:
        candidate = re.sub(r"\s*#shorts\b", "", str(fallback_title or "WonderTale Kids Story"), flags=re.IGNORECASE).strip()
    if len(candidate) > 64:
        trimmed = candidate[:64].rsplit(" ", 1)[0].strip(" ,:-;")
        candidate = trimmed if len(trimmed) >= 18 else candidate[:64].strip()
    return candidate or "A Magical Secret in the Woods!"


def format_youtube_description(raw_desc: str, title: str, moral: str, series: str) -> str:
    """Keep description warm and concise with clean hashtags placed in description."""
    desc = str(raw_desc or "").strip()
    if not desc:
        desc = (
            f"{title} — A 3D animated storybook adventure from {series}!\n\n"
            f"Today's Moral: {moral}\n\n"
            "Subscribe to WonderTale Kids (@WonderTaleKidsShorts) for magical new stories every day."
        )
    hashtags = ["#Shorts", "#WonderTaleKids", "#3DAnimation", "#KidsStories", "#MoralStories", "#BedtimeStories"]
    missing = [h for h in hashtags if h.lower() not in desc.lower()]
    if missing:
        desc = f"{desc.rstrip()}\n\n{' '.join(missing)}"
    return desc[:4900]


def format_thumbnail_hook(raw_hook: str, title: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9\s'!?-]", " ", str(raw_hook or "")).strip()
    words = [w for w in cleaned.split() if w]
    if 3 <= len(words) <= 5:
        return " ".join(words).upper()
    if len(words) > 5:
        return " ".join(words[:5]).upper()
    title_words = [
        w for w in re.sub(r"[^A-Za-z0-9\s'!?-]", " ", title).split()
        if w.lower() not in {"the", "and", "of", "in", "a", "an"}
    ]
    chosen = title_words[:4] if len(title_words) >= 3 else title.split()[:4]
    return " ".join(chosen).upper() or "MAGICAL FOREST SECRET"


def synthesize_unique_visual_prompt(
    idx: int,
    narration: str,
    char_key: str,
    emotion: str,
    bg_setting: str,
    used_prompts: set[str],
) -> str:
    """Construct a unique concrete 3D scene/camera prompt when LLM omits or repeats one."""
    char_labels = {
        "fox_cub": "cute fluffy orange fox cub",
        "little_bear": "adorable round brown bear cub",
        "wise_owl": "friendly big-eyed wise owl",
        "sunny_bunny": "fluffy cream-white bunny with floppy ears",
        "star_buddy": "glowing golden little star character",
    }
    angle_pool = [
        "extreme close-up hero reaction shot",
        "low-angle wide forest clearing shot",
        "over-the-shoulder mystery reveal shot",
        "dynamic side-tracking motion shot",
        "warm cozy lantern-lit medium shot",
        "dramatic treetop canopy view",
        "heartwarming golden-hour wide celebration shot",
        "magical starry hilltop silhouette shot",
    ]
    location_pool = [
        "beside mossy ancient oak roots",
        "along a shimmering pebble brook",
        "near glowing woodland mushrooms",
        "inside a cozy hollow tree doorway",
        "on a grassy hilltop overlooking misty pines",
        "under sparkling firefly blossoms",
        "around a sunlit clover glade",
        "beneath a sweeping starry sky bridge",
    ]
    char_desc = char_labels.get(char_key, "cute expressive animal character")
    angle = angle_pool[idx % len(angle_pool)]
    location = location_pool[idx % len(location_pool)]
    snippet = clean_narration(narration).rstrip(".!?")
    candidate = f"{angle} of {char_desc} looking {emotion} {location} ({bg_setting.replace('_', ' ')}), {snippet}"
    norm = re.sub(r"[^a-z0-9]+", " ", candidate.lower()).strip()
    if norm in used_prompts:
        candidate = f"{candidate}, camera angle #{idx + 1}"
    used_prompts.add(re.sub(r"[^a-z0-9]+", " ", candidate.lower()).strip())
    return candidate


def build_deterministic_story(episode: dict[str, str]) -> dict[str, Any]:
    """Deterministic child-safe 7-shot moral story (~75-85 words, 30-38s) with immediate hook."""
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
        "fox_cub": "Pip Fox",
        "little_bear": "Barnaby Bear",
        "wise_owl": "Ollie Owl",
        "sunny_bunny": "Clover Bunny",
        "star_buddy": "Twinkle Star",
    }
    friend_names = {
        "fox_cub": "Pip",
        "little_bear": "Barnaby",
        "wise_owl": "Wise Owl",
        "sunny_bunny": "Clover",
        "star_buddy": "Star Buddy",
    }
    char_visuals = {
        "fox_cub": "cute orange fox cub with big sparkling amber eyes",
        "little_bear": "adorable fluffy brown bear cub",
        "wise_owl": "kind feathered wise owl with round golden eyes",
        "sunny_bunny": "soft cream bunny with floppy pink-lined ears",
        "star_buddy": "bright glowing golden star companion with tiny boots",
    }

    h_name = hero_names.get(hero, "Pip")
    f_name = friend_names.get(friend, "Clover")
    m_name = friend_names.get(mentor, "Wise Owl")
    h_vis = char_visuals.get(hero, "cute animal hero")
    f_vis = char_visuals.get(friend, "cute animal friend")
    m_vis = char_visuals.get(mentor, "wise animal mentor")

    short_moral = " ".join(moral.strip().rstrip(".").split()[:9])
    if not short_moral:
        short_moral = "kindness shared with friends multiplies every smile"

    scenes = [
        {
            "sceneIndex": 0,
            "narration": f"Wait—why was a golden light pulsing beneath {h_name}'s paws?",
            "character_key": hero,
            "emotion": "surprised",
            "action_preset": "peek_wonder",
            "bg_setting": palette,
            "visual_prompt": f"Dramatic close-up low-angle shot of {h_vis} looking wide-eyed with amazement as a mysterious warm golden glow shines up from mossy tree roots onto its furry face",
            "caption_badge": "WHAT IS THAT?",
            "sfx_cue": "TWINKLE!",
        },
        {
            "sceneIndex": 1,
            "narration": f"{h_name} uncovered a tiny glowing treasure hidden in the leaves!",
            "character_key": hero,
            "emotion": "curious",
            "action_preset": "bounce_talk",
            "bg_setting": "magic_woods" if palette != "magic_woods" else "sunny_meadow",
            "visual_prompt": f"Over-the-shoulder shot of {h_vis} brushing aside vibrant emerald fern leaves to reveal a shimmering golden storybook treasure resting on velvety moss",
            "caption_badge": "SECRET DISCOVERY",
            "sfx_cue": "POP!",
        },
        {
            "sceneIndex": 2,
            "narration": f"Suddenly, {f_name} rushed in, searching desperately for the very same spark.",
            "character_key": friend,
            "emotion": "curious",
            "action_preset": "hop_in",
            "bg_setting": "cozy_cottage" if palette != "cozy_cottage" else "sunny_meadow",
            "visual_prompt": f"Dynamic wide shot of {f_vis} dashing down a winding sunlit woodland trail with worried wide eyes, autumn leaves swirling around tiny paws",
            "caption_badge": "A WORRIED FRIEND",
            "sfx_cue": "BOING!",
        },
        {
            "sceneIndex": 3,
            "narration": "Only one treasure existed—who deserved to keep the magic?",
            "character_key": hero,
            "emotion": "surprised",
            "action_preset": "bounce_talk",
            "bg_setting": palette,
            "visual_prompt": f"Eye-level two-shot across a sparkling forest brook showing {h_vis} clutching the glowing treasure while {f_vis} looks sad and hopeful nearby",
            "caption_badge": "TOUGH CHOICE",
            "sfx_cue": "",
        },
        {
            "sceneIndex": 4,
            "narration": f"High above, {m_name} whispered a secret that changed everything.",
            "character_key": mentor,
            "emotion": "caring",
            "action_preset": "wave_hello",
            "bg_setting": "starry_night" if palette != "starry_night" else "cozy_cottage",
            "visual_prompt": f"Warm medium shot looking up toward a cozy lantern-lit hollow oak branch where {m_vis} leans down with a gentle knowing smile and warm amber rim light",
            "caption_badge": "WISE SECRET",
            "sfx_cue": "CHIME!",
        },
        {
            "sceneIndex": 5,
            "narration": f"{h_name} smiled bravely and placed the glow right between them.",
            "character_key": hero,
            "emotion": "determined",
            "action_preset": "bounce_talk",
            "bg_setting": palette,
            "visual_prompt": f"Heartwarming close-up of tiny paws holding the radiant golden light together on a flower-covered meadow stone as brilliant warm sunbeams break through the clouds",
            "caption_badge": "SHARED MAGIC",
            "sfx_cue": "TWINKLE!",
        },
        {
            "sceneIndex": 6,
            "narration": f"Instantly golden magic burst skyward—because {short_moral.lower()}.",
            "character_key": friend,
            "emotion": "happy",
            "action_preset": "celebrate",
            "bg_setting": palette,
            "visual_prompt": f"Sweeping wide aerial celebration shot of {h_vis} and {f_vis} cheering joyfully together on a lush hilltop as swirling golden fireflies and magic sparkles fill the sky",
            "caption_badge": "PURE JOY",
            "sfx_cue": "CHIME!",
        },
    ]

    scenes = enforce_word_budget(scenes)
    yt_title = format_youtube_title(f"Why {h_name} Gave Away This Magic Treasure!", title)
    yt_desc = format_youtube_description("", title, moral, series)
    thumb_hook = format_thumbnail_hook("", title)
    tags = [
        "WonderTale Kids",
        "3D storybook shorts",
        "kids moral stories",
        "animated kids stories",
        "bedtime stories for kids",
        "family storytelling",
        series,
        "Shorts",
    ]
    return {
        "sr_no": episode.get("Sr. No.", ""),
        "series": series,
        "title": title,
        "moral": moral,
        "theme_palette": palette,
        "thumbnail_hook": thumb_hook,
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
    """Validate LLM story JSON and clamp into strict 6-8 shot, 30-40s retention schema."""
    if not isinstance(raw_story, dict):
        raise ValueError("Story payload is not a JSON object.")

    raw_scenes = raw_story.get("scenes")
    if not isinstance(raw_scenes, list) or len(raw_scenes) < 6:
        raise ValueError("Story must contain at least 6 scenes to normalize.")

    title = str(raw_story.get("title") or episode.get("Title") or "A Kind Little Story").strip()
    moral = str(raw_story.get("moral") or episode.get("Moral") or "Kindness makes every day brighter").strip()
    series = episode.get("Series") or "WonderTale Classics"
    palette = normalize_palette(raw_story.get("theme_palette"), episode.get("Setting", ""))

    used_visual_prompts: set[str] = set()
    normalized_scenes: list[dict[str, Any]] = []
    for idx, sc in enumerate(raw_scenes[:8]):
        if not isinstance(sc, dict):
            continue
        narration = clean_narration(str(sc.get("narration", "")))
        if not narration:
            continue
        char_key = normalize_character(sc.get("character_key"))
        emotion = normalize_emotion(sc.get("emotion"))
        bg_setting = normalize_palette(sc.get("bg_setting"), palette)

        raw_vp = clean_narration(str(sc.get("visual_prompt") or sc.get("scene_description") or ""))
        vp_norm = re.sub(r"[^a-z0-9]+", " ", raw_vp.lower()).strip()
        if len(raw_vp) < 25 or vp_norm in used_visual_prompts:
            visual_prompt = synthesize_unique_visual_prompt(
                len(normalized_scenes), narration, char_key, emotion, bg_setting, used_visual_prompts
            )
        else:
            visual_prompt = raw_vp
            used_visual_prompts.add(vp_norm)

        normalized_scenes.append(
            {
                "sceneIndex": len(normalized_scenes),
                "narration": narration,
                "character_key": char_key,
                "emotion": emotion,
                "action_preset": normalize_action(sc.get("action_preset")),
                "bg_setting": bg_setting,
                "visual_prompt": visual_prompt,
                "caption_badge": normalize_caption_badge(sc.get("caption_badge"), "STORY BEAT"),
                "sfx_cue": normalize_sfx(sc.get("sfx_cue")),
            }
        )

    # Ensure strictly 6-8 distinct shots.
    if len(normalized_scenes) < 6:
        raise ValueError(f"Normalized scene count {len(normalized_scenes)} below minimum 6.")

    # Guard against slow "Once upon a time" / "One sunny morning" openers on Shot 0
    if has_slow_opener(normalized_scenes[0]["narration"]):
        fallback_story = build_deterministic_story(episode)
        normalized_scenes[0]["narration"] = fallback_story["scenes"][0]["narration"]

    normalized_scenes = enforce_word_budget(normalized_scenes)
    total_words = sum(len(s["narration"].split()) for s in normalized_scenes)
    if total_words < 45 or total_words > 115:
        raise ValueError(f"Story total word count {total_words} outside crisp 30-40s target range (45-115).")

    yt_title = format_youtube_title(raw_story.get("youtube_title") or title, title)
    yt_desc = format_youtube_description(raw_story.get("youtube_description") or "", title, moral, series)
    thumb_hook = format_thumbnail_hook(raw_story.get("thumbnail_hook") or "", yt_title)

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
        tags = ["WonderTale Kids", "3D storybook shorts", "kids moral stories", "animated kids stories", "Shorts"]

    return {
        "sr_no": episode.get("Sr. No.", ""),
        "series": series,
        "title": title,
        "moral": moral,
        "theme_palette": palette,
        "thumbnail_hook": thumb_hook,
        "scenes": normalized_scenes,
        "youtube_title": yt_title,
        "youtube_description": yt_desc,
        "tags": tags,
        "generator": generator_name,
    }


def generate_story_with_gemini(episode: dict[str, str]) -> dict[str, Any]:
    """Generate story using google-genai (3.8-flash -> 2.5-flash -> 3.5-flash-lite -> 3.1-pro-preview -> fallback)."""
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
You are the head 3D Pixar-style children's storybook writer and Shorts retention director for "WonderTale Kids" (@WonderTaleKidsShorts).
Write a vibrant, high-retention, 100% child-safe 3D animated storybook Short engineered for a crisp 30-40 second runtime.

Episode Brief:
- Series: {episode.get('Series', 'WonderTale Classics')}
- Title: {episode.get('Title', '')}
- Moral: {episode.get('Moral', '')}
- Suggested Characters: {episode.get('Characters', '')}
- Suggested Setting: {episode.get('Setting', '')}
- Notes: {episode.get('Notes', '')}

STRICT RETENTION, SCENE COUNT, VISUAL & JSON RULES:
1. Return ONLY valid JSON with exact top-level keys:
   "title", "moral", "theme_palette", "thumbnail_hook", "scenes", "youtube_title", "youtube_description", "tags"
2. "theme_palette" MUST be one of:
   "sunny_meadow", "starry_night", "cozy_cottage", "magic_woods"
3. CRITICAL SCENE COUNT RULE (MANDATORY):
   - "scenes" MUST contain AT LEAST 6 and AT MOST 8 distinct scene objects (PREFER EXACTLY 7 SCENES: sceneIndex 0, 1, 2, 3, 4, 5, 6).
   - Returning fewer than 6 scenes will FAIL validation! Follow this 7-beat flow so you always output 7 distinct scenes:
     * sceneIndex 0: Immediate 2-second curiosity hook (mystery/discovery/dilemma in first 4 words)
     * sceneIndex 1: Hero investigates or uncovers the magical surprise
     * sceneIndex 2: Friend enters with an urgent problem or contrast
     * sceneIndex 3: Shared dilemma / conflict deepens
     * sceneIndex 4: Wise mentor or sudden turning-point clue
     * sceneIndex 5: Brave, kind action / choice by the hero
     * sceneIndex 6: Joyful magical payoff & warm moral takeaway
4. IMMEDIATE 2-SECOND CURIOSITY HOOK (Shot 0):
   - Shot 0 MUST drop the viewer straight into a surprising discovery, urgent mystery, or funny dilemma in the first 4 words!
   - NEVER open with slow intros like "Once upon a time", "One sunny morning", "One starry evening", "One day", "In a faraway", or "Welcome to".
5. Crisp 30-40 second pacing:
   - Total spoken words across ALL 6 to 8 scenes combined MUST be between 58 and 92 words.
   - Keep each individual scene "narration" concise: 8 to 11 spoken words per scene (no stage directions, no asterisks, no emojis).
6. UNIQUE VISUAL PROMPT PER SHOT (CRITICAL):
   - Every single scene object MUST include a concrete, unique "visual_prompt" (20-35 words) describing the 3D Pixar-style animal character(s), dynamic action/interaction, exact facial expression, warm lighting, and a wide cinematic camera angle + distinct background setting.
   - NEVER repeat the same background or composition across two scenes!
7. Each scene object in "scenes" MUST contain exact keys:
   - "sceneIndex": integer starting at 0 (0, 1, 2, 3, 4, 5, 6...)
   - "narration": string (8-11 spoken words)
   - "visual_prompt": concrete, unique 3D storybook wide/action scene description
   - "character_key": one of "fox_cub", "little_bear", "wise_owl", "sunny_bunny", "star_buddy"
   - "emotion": one of "happy", "curious", "surprised", "determined", "caring"
   - "action_preset": one of "bounce_talk", "hop_in", "wave_hello", "peek_wonder", "celebrate"
   - "bg_setting": one of "sunny_meadow", "starry_night", "cozy_cottage", "magic_woods"
   - "caption_badge": 2 to 5 UPPERCASE words summarizing the beat
   - "sfx_cue": one of "CHIME!", "BOING!", "TWINKLE!", "POP!", or "" (use 3-4 cues at fun twists/climax)
8. "thumbnail_hook": 3 to 5 bold curiosity words for the cover image.
9. "youtube_title": punchy, curiosity-driven title strictly UNDER 65 characters (target 40-58 chars; NEVER append "| Kids Moral Story #Shorts").
10. "youtube_description": warm 2-3 sentence family-friendly summary + moral + clean hashtags (#Shorts #WonderTaleKids #3DAnimation #KidsStories #MoralStories #BedtimeStories); "tags" array of 7-10 clean search tags.
""".strip()

    models_env = os.environ.get("GEMINI_MODELS", "").strip()
    models = [m.strip() for m in models_env.split(",") if m.strip()] if models_env else list(DEFAULT_GEMINI_MODELS)

    for model_name in models:
        cur_prompt = prompt
        for attempt in range(1, 3):
            try:
                log(f"Generating story script with {model_name} (attempt {attempt}/2)...")
                response = client.models.generate_content(
                    model=model_name,
                    contents=cur_prompt,
                    config=types.GenerateContentConfig(
                        temperature=0.75,
                        response_mime_type="application/json",
                    ),
                )
                raw_text = (response.text or "").strip()
                raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.MULTILINE)
                parsed = json.loads(raw_text)
                story = validate_and_normalize_story(parsed, episode, model_name)
                total_w = sum(len(s["narration"].split()) for s in story["scenes"])
                log(f"Gemini ({model_name}) generated {len(story['scenes'])} shots ({total_w} words).")
                return story
            except Exception as exc:
                err_str = str(exc)
                err_upper = err_str.upper()
                if "404" in err_upper or "NOT_FOUND" in err_upper:
                    log(f"Gemini model {model_name} unavailable (404/NOT_FOUND); switching to next model.")
                    break
                log(f"Gemini model {model_name} attempt {attempt} failed ({exc}).")
                if attempt == 1:
                    cur_prompt = (
                        f"{prompt}\n\n"
                        "CRITICAL RETRY NOTE: Your previous output failed validation "
                        f"({err_str}). You MUST return valid JSON whose 'scenes' array "
                        "contains AT LEAST 6 and AT MOST 8 scene objects (prefer 7 scenes, "
                        "sceneIndex 0 through 6) totaling 58-92 spoken words."
                    )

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


def verify_audio_track(path: Path, label: str, min_duration: float = 10.0, min_mean_db: float = -40.0) -> None:
    """Verify narration/mix audio exists, duration > 10s, and ffmpeg volumedetect mean_volume > -40 dB."""
    if not path.is_file() or path.stat().st_size < 4096:
        raise RuntimeError(f"[VOICE CHECK FAILED] Missing or empty {label}: {path}")
    info = ffprobe_media(path)
    duration = float(info.get("format", {}).get("duration", 0.0))
    if duration <= min_duration:
        raise RuntimeError(
            f"[VOICE CHECK FAILED] {label} duration {duration:.2f}s <= {min_duration:.1f}s ({path})"
        )
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True,
        text=True,
    )
    out = f"{proc.stdout}\n{proc.stderr}"
    m = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", out)
    if not m:
        raise RuntimeError(f"[VOICE CHECK FAILED] volumedetect could not measure {label} ({path}).")
    mean_db = float(m.group(1))
    if mean_db <= min_mean_db:
        raise RuntimeError(
            f"[VOICE CHECK FAILED] {label} is silent/too quiet (mean_volume={mean_db:.1f} dB <= {min_mean_db:.1f} dB)."
        )
    log(f"Voice check passed ({label}): duration={duration:.2f}s, mean_volume={mean_db:.1f} dB")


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
    if duration < 26.0 or duration > 48.0:
        raise RuntimeError(f"Video duration {duration:.2f}s outside expected Shorts range (26-48s).")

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
    client_id = (os.environ.get("YOUTUBE_CLIENT_ID") or os.environ.get("GOOGLE_CLIENT_ID") or "").strip()
    client_secret = (os.environ.get("YOUTUBE_CLIENT_SECRET") or os.environ.get("GOOGLE_CLIENT_SECRET") or "").strip()
    refresh_token = (os.environ.get("YOUTUBE_REFRESH_TOKEN") or os.environ.get("GOOGLE_REFRESH_TOKEN") or "").strip()
    if not (client_id and client_secret and refresh_token):
        raise RuntimeError(
            "Missing YouTube OAuth env vars (YOUTUBE_CLIENT_ID/GOOGLE_CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN)."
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
    made_for_kids = is_truthy(os.environ.get("MADE_FOR_KIDS", "false"))
    yt_title = format_youtube_title(script.get("youtube_title", ""), script.get("title", "WonderTale Kids"))
    yt_desc = format_youtube_description(
        script.get("youtube_description", ""),
        script.get("title", yt_title),
        script.get("moral", ""),
        script.get("series", "WonderTale Classics"),
    )
    log(f"Uploading YouTube Short: title={yt_title!r} ({len(yt_title)} chars), madeForKids={made_for_kids}, privacy={privacy_status}")
    body = {
        "snippet": {
            "title": yt_title,
            "description": yt_desc[:5000],
            "tags": script["tags"],
            "categoryId": "1",
            "defaultLanguage": "en",
            "defaultAudioLanguage": "en-US",
        },
        "status": {
            "privacyStatus": privacy_status,
            "selfDeclaredMadeForKids": made_for_kids,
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
                "privacyStatus": privacy_status if privacy_status in ("public", "unlisted", "private") else "public",
            },
        },
    ).execute()
    playlist_id = created["id"]
    log(f"Created playlist '{playlist_title}' ({playlist_id})")
    return playlist_id, playlist_title


def add_video_to_playlist(youtube: Any, playlist_id: str, video_id: str) -> None:
    try:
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
    except HttpError as exc:
        err_text = str(exc)
        if exc.resp.status == 409 or "alreadyExists" in err_text or "playlistItemDuplicate" in err_text:
            log(f"Warning: video {video_id} already exists in playlist {playlist_id}; continuing.")
            return
        log(f"Warning: playlist insert failed (status={exc.resp.status}): {exc}")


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
    records = load_published_records()
    today_prefix = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    return sum(
        1
        for rec in records
        if str(rec.get("published_at", "")).startswith(today_prefix)
    )


def append_published_record(record: dict[str, Any]) -> None:
    existing = load_published_records()
    existing.append(record)
    PUBLISHED_PATH.write_text(json.dumps(existing, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log(f"Appended published record to {PUBLISHED_PATH.name}")


def is_manual_or_unlimited_run(args: argparse.Namespace) -> bool:
    """Return True when run is manual/explicit so daily auto-cap does not block uploads."""
    if args.sr_no is not None and str(args.sr_no).strip() != "":
        return True
    if is_truthy(os.environ.get("UNLIMITED_UPLOADS")) or is_truthy(os.environ.get("MANUAL_RUN")):
        return True
    if os.environ.get("GITHUB_EVENT_NAME", "").strip().lower() == "workflow_dispatch":
        return True
    return False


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
        default=(os.environ.get("PRIVACY_STATUS") or os.environ.get("YOUTUBE_PRIVACY_STATUS") or "public").strip().lower(),
        help="YouTube upload privacy status (public, unlisted, or private)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    offline_smoke = bool(args.offline_smoke)
    use_synthetic = bool(args.synthetic or offline_smoke)
    env_dry_run = is_truthy(os.environ.get("DRY_RUN", "false"))
    dry_run = bool(args.dry_run or env_dry_run or use_synthetic)
    privacy_status = args.privacy_status.strip().lower()

    max_per_day_raw = os.environ.get("MAX_SHORTS_PER_DAY", str(DEFAULT_MAX_SHORTS_PER_DAY)).strip()
    max_per_day = int(max_per_day_raw) if max_per_day_raw.isdigit() else DEFAULT_MAX_SHORTS_PER_DAY
    if not dry_run and not is_manual_or_unlimited_run(args) and max_per_day > 0:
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

    if not dry_run:
        dup_before = find_duplicate_published(episode.get("Sr. No."), episode.get("Title"))
        if dup_before is not None:
            log(
                f"[DUPLICATE GUARD] Episode Sr. No. {episode.get('Sr. No.')!r} "
                f"({episode.get('Title')!r}) is already recorded in published.json "
                f"(YouTube ID: {dup_before.get('youtube_id', '')}). Skipping generation & upload."
            )
            return 0

    if use_synthetic:
        story = build_deterministic_story(episode)
    else:
        story = generate_story_with_gemini(episode)

    SCRIPT_PATH.write_text(json.dumps(story, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log(f"Wrote story script to {SCRIPT_PATH}")

    render_fps = os.environ.get("RENDER_FPS", "30").strip() or "30"
    voice_cmd = [sys.executable, str(ROOT_DIR / "voice.py"), "--script", str(SCRIPT_PATH), "--fps", render_fps]
    if offline_smoke:
        voice_cmd.append("--synthetic")
    run_subprocess(voice_cmd, "voice.py")

    if not LINES_PATH.is_file() or not MIX_PATH.is_file():
        raise RuntimeError("voice.py did not produce expected data/lines.json and audio/mix.m4a")

    lines_meta = json.loads(LINES_PATH.read_text(encoding="utf-8"))
    voice_used = str(lines_meta.get("voice_used") or "").strip()
    if not offline_smoke and (not voice_used or "synthetic" in voice_used.lower()):
        raise RuntimeError(
            f"[VOICE CHECK FAILED] Real TTS voiceover required, but lines.json recorded voice_used={voice_used!r}."
        )
    if NARRATION_PATH.is_file():
        verify_audio_track(NARRATION_PATH, "narration.wav")
    elif not offline_smoke:
        raise RuntimeError(f"[VOICE CHECK FAILED] Missing pure narration track: {NARRATION_PATH}")
    verify_audio_track(MIX_PATH, "audio/mix.m4a")

    shots_cmd = [
        sys.executable,
        str(SHOTS_SCRIPT_PATH),
        "--script",
        str(SCRIPT_PATH),
        "--manifest",
        str(MANIFEST_PATH),
    ]
    if offline_smoke:
        shots_cmd.append("--allow-fallback")
    run_subprocess(shots_cmd, "generate_storybook_shots.py")

    if not MANIFEST_PATH.is_file():
        raise RuntimeError(f"generate_storybook_shots.py did not produce {MANIFEST_PATH}")

    run_subprocess(["node", str(ROOT_DIR / "render.mjs")], "render.mjs")
    validate_outputs()

    if dry_run:
        reason = (
            "offline-smoke"
            if offline_smoke
            else ("synthetic" if args.synthetic else ("placeholder" if args.allow_placeholder and sheet_ctx is None else "DRY_RUN=true"))
        )
        log(f"Skipping YouTube upload & Sheet update ({reason}). Artifacts ready in output/.")
        return 0

    # Strict duplicate guard right before upload (checks both sr_no and normalized story title)
    dup_pre_upload = (
        find_duplicate_published(story.get("sr_no"), story.get("title"))
        or find_duplicate_published(episode.get("Sr. No."), episode.get("Title"))
    )
    if dup_pre_upload is not None:
        raise RuntimeError(
            f"[DUPLICATE GUARD] Refusing duplicate YouTube upload for Sr. No. {story.get('sr_no')!r} "
            f"({story.get('title')!r}); already exists in published.json (yt={dup_pre_upload.get('youtube_id', '')})."
        )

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
            "sheet_title": episode.get("Title", ""),
            "youtube_title": story.get("youtube_title", ""),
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
