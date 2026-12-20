#!/usr/bin/env python3
"""Zero Margin — Automated US Extreme Survival YouTube Shorts Orchestrator.

Reads pending survival topics from Google Sheets (SPREADSHEET_ID / GOOGLE_SHEET_ID /
SHORTS_SHEET_ID), auto-replenishes fresh non-duplicate topics via Gemini when no
pending rows remain, generates 22-28s (55-70 word) high-retention scripts with a
brutal 0-2s mid-crisis hook and reach-safety filter, synthesizes a deep US male
documentary voiceover (voice.py), generates dark cinematic survival 9:16 visuals
(scripts/generate_storybook_shots.py), renders via render.mjs, validates audio/video,
and uploads to YouTube (Not Made for Kids, Category 27 Education, en-US).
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

DEFAULT_CHANNEL_NAME = "Zero Margin"
DEFAULT_CATEGORY_ID = "27"  # Education (high trust/RPM for survival documentaries)
DEFAULT_SHEET_TAB = "Survival Queue"
DEFAULT_MAX_SHORTS_PER_DAY = 2
DEFAULT_GEMINI_MODELS = (
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.0-flash",
    "gemini-3-flash-preview",
    "gemini-3.8-flash",
)
SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
YOUTUBE_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
]

VALID_PALETTES = (
    "cave_diving",
    "everest_ridge",
    "deep_sea",
    "arctic_ice",
    "desert_canyon",
    "underground_mine",
)
VALID_EMOTIONS = ("tense", "urgent", "claustrophobic", "dread", "relief")
VALID_ACTIONS = ("push_in", "pull_back", "drift_left", "drift_right", "shake_impact")
VALID_SFX = ("BOOM!", "THUD!", "HEARTBEAT!", "WHOOSH!", "PING!", "SNAP!", "")

# Required columns (with legacy aliases supported transparently).
SHEET_COLUMNS = [
    "Sr No",
    "Topic",
    "Angle / Hook",
    "Category",
    "Status",
    "Video URL",
    "Upload Date",
]

HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "Sr No": ("srno", "sr", "id", "index", "num", "number", "episodeno"),
    "Topic": ("topic", "title", "story", "case", "subject", "event"),
    "Angle / Hook": ("anglehook", "angle", "hook", "notes", "summary", "moral", "description"),
    "Category": ("category", "series", "niche", "environment", "setting", "type"),
    "Status": ("status", "state"),
    "Video URL": ("videourl", "youtubeurl", "url", "link"),
    "Upload Date": ("uploaddate", "publishedat", "date", "uploadedat"),
}

FORBIDDEN_SLOW_OPENERS = (
    "in this video",
    "once upon a time",
    "welcome to",
    "hello everyone",
    "hey guys",
    "today we",
    "have you ever wondered",
    "imagine a world",
    "one sunny morning",
    "one day",
    "long ago",
    "in a world",
    "let's talk about",
    "before we begin",
)

FORBIDDEN_OUTRO_CTAS = (
    "subscribe",
    "follow for more",
    "like and subscribe",
    "drop a comment",
    "comment below",
    "thanks for watching",
    "thank you for watching",
    "hit the bell",
    "see you next time",
    "in conclusion",
    "moral of the story",
)

# Safety / Reach Filter: avoid YouTube-suppressed graphic words in titles, scripts, descriptions, and tags.
SUPPRESSED_TERM_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    (r"\bdied\s+brutally\b", "ran out of time"),
    (r"\bbrutal\s+death\b", "critical failure"),
    (r"\bdead\s+bodies\b", "lost explorers"),
    (r"\bdead\s+body\b", "lost explorer"),
    (r"\bkill(?:ed|ing)?\s+himself\b", "took a fatal gamble"),
    (r"\bkill(?:ed|ing)?\s+herself\b", "took a fatal gamble"),
    (r"\bself[\s-]*harm\b", "extreme risk"),
    (r"\bsuicid(?:e|al)\b", "no-margin gamble"),
    (r"\bcorpses\b", "remains"),
    (r"\bcorpse\b", "remains"),
    (r"\bmutilat(?:ed|ing|ion)\b", "severely damaged"),
    (r"\bdismember(?:ed|ing|ment)\b", "torn apart"),
    (r"\bdecapitat(?:ed|ing|ion)\b", "catastrophic impact"),
    (r"\bbloodbath\b", "catastrophe"),
    (r"\bslaughter(?:ed|ing)?\b", "overwhelmed"),
    (r"\bgory\b", "harrowing"),
    (r"\bgore\b", "extreme danger"),
    (r"\brotting\s+body\b", "forgotten wreckage"),
)

SURVIVAL_HASHTAGS = ("#survival", "#truestory", "#cavediving", "#deepsea", "#shorts")

CURATED_SURVIVAL_BANK: list[dict[str, str]] = [
    {
        "Topic": "Why Divers Never Enter Jacob's Well Past 120 Feet",
        "Angle / Hook": "A tight limestone chimney drops into pitch-black silt where zero-visibility silt-outs trap even veteran cave divers.",
        "Category": "Cave Diving",
    },
    {
        "Topic": "How One Loose Carabiner Stranded a Climber in Everest's Death Zone",
        "Angle / Hook": "At 28,000 feet above sea level, minus-40 winds steal oxygen faster than a broken valve can be replaced.",
        "Category": "Mountain Survival",
    },
    {
        "Topic": "The 1912 Ship Trapped in Antarctic Ice for 10 Months",
        "Angle / Hook": "Twenty-eight sailors watched pack ice crush their wooden hull inch by inch 1,000 miles from rescue.",
        "Category": "Arctic Expedition",
    },
    {
        "Topic": "How a Saturation Diver Survived 30 Minutes Without Air at 300 Feet",
        "Angle / Hook": "When a North Sea vessel drifted off dynamic positioning, his severed umbilical left freezing darkness and 5 minutes of bailout gas.",
        "Category": "Deep Sea",
    },
    {
        "Topic": "Why the World's Deepest Cave Swallowed a Rescue Team for 11 Days",
        "Angle / Hook": "Flash floods turned a narrow rock fissure into a roaring underground siphon 3,000 feet beneath the surface.",
        "Category": "Cave Diving",
    },
    {
        "Topic": "How Two Miners Survived 17 Days Trapped Under 2,300 Feet of Rock",
        "Angle / Hook": "With two spoonfuls of tuna every 48 hours and rising 90-degree humidity, a single drill bit became their lifeline.",
        "Category": "Underground Rescue",
    },
    {
        "Topic": "The Submarine Hull Glitch That Trapped 5 Men 1,500 Feet Deep",
        "Angle / Hook": "Tangled cables locked their rescue craft to the seabed while carbon dioxide levels climbed toward critical limits.",
        "Category": "Deep Sea",
    },
    {
        "Topic": "How a Solo Hiker Escaped a 3-Foot Canyon Crack After 127 Hours",
        "Angle / Hook": "An 800-pound boulder shifted silently in Utah's desert, pinning his wrist with only half a liter of water left.",
        "Category": "Desert Survival",
    },
    {
        "Topic": "Why Mount K2's Bottleneck Couloir Stops Even Record-Breaking Climbers",
        "Angle / Hook": "A hanging glacier the size of a skyscraper looms directly over the only fixed-rope exit above 26,000 feet.",
        "Category": "Mountain Survival",
    },
    {
        "Topic": "How a Coast Guard Swimmer Pulled 34 Crew Off a Sinking Freighter",
        "Angle / Hook": "Thirty-foot Atlantic waves flipped life rafts inside out while howling sleet cut helicopter visibility to zero.",
        "Category": "Ocean Rescue",
    },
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


def normalize_header(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(name or "").strip().lower())


def is_truthy(val: str | None) -> bool:
    return str(val or "").strip().lower() in {"1", "true", "yes", "y", "on"}


def resolve_spreadsheet_id() -> str:
    """Read spreadsheet ID across SPREADSHEET_ID, GOOGLE_SHEET_ID, or SHORTS_SHEET_ID."""
    for key in ("SPREADSHEET_ID", "GOOGLE_SHEET_ID", "SHORTS_SHEET_ID"):
        val = os.environ.get(key, "").strip()
        if val:
            return val
    raise RuntimeError("Missing spreadsheet ID env var (SPREADSHEET_ID / GOOGLE_SHEET_ID / SHORTS_SHEET_ID).")


def apply_safety_filter(text: str) -> str:
    """Replace YouTube-suppressed graphic words with algorithm-safe documentary phrasing."""
    out = str(text or "")
    for pattern, replacement in SUPPRESSED_TERM_REPLACEMENTS:
        out = re.sub(pattern, replacement, out, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", out).strip()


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
    meta = sheets_service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
    sheets = meta.get("sheets", [])
    if not sheets:
        raise RuntimeError("Spreadsheet has no sheets/tabs.")
    titles = [s["properties"]["title"] for s in sheets]
    if tab:
        for t in titles:
            if t.strip().lower() == tab.lower():
                return t
        log(f"WARN Tab '{tab}' not found; falling back to first tab '{titles[0]}'.")
    for preferred in (DEFAULT_SHEET_TAB, "Survival Topics", "Topics", "Shorts Topics", "Queue"):
        for t in titles:
            if t.strip().lower() == preferred.lower():
                return t
    return titles[0]


def normalize_sr_no(sr_no: Any) -> str:
    raw = str(sr_no or "").strip()
    if not raw:
        return ""
    if raw.isdigit():
        return raw.lstrip("0") or "0"
    return raw


def normalize_topic_key(title: Any) -> str:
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
    target_title = normalize_topic_key(title)

    for rec in recs:
        rec_sr = normalize_sr_no(rec.get("sr_no"))
        if target_sr and rec_sr and target_sr == rec_sr:
            return rec
        if target_title:
            for key in ("title", "topic", "sheet_title", "youtube_title"):
                if target_title == normalize_topic_key(rec.get(key)):
                    return rec
    return None


def resolve_column_indices(headers: list[Any]) -> dict[str, int]:
    """Map canonical Zero Margin columns against either new or legacy Google Sheet headers."""
    header_map: dict[str, int] = {}
    for idx, h in enumerate(headers):
        norm = normalize_header(str(h))
        if norm:
            header_map[norm] = idx

    col_indices: dict[str, int] = {}
    for pos, col_name in enumerate(SHEET_COLUMNS):
        matched_idx = None
        for alias in HEADER_ALIASES.get(col_name, (normalize_header(col_name),)):
            if alias in header_map:
                matched_idx = header_map[alias]
                break
        col_indices[col_name] = matched_idx if matched_idx is not None else pos
    return col_indices


def extract_json_payload(raw_text: str) -> Any:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"(\{.*\}|\[.*\])", text, flags=re.DOTALL)
        if m:
            return json.loads(m.group(0))
        raise


def generate_survival_topics_for_sheet(existing_topics: set[str], count: int = 8) -> list[dict[str, str]]:
    """Auto-generate fresh non-duplicate Extreme Survival topics via Gemini (with curated bank fallback)."""
    api_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    fresh: list[dict[str, str]] = []
    seen = set(existing_topics)

    if api_key:
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=api_key)
            avoid_list = ", ".join(list(existing_topics)[:25]) or "none"
            prompt = (
                f"Generate {count} fresh, real-world US high-CTR Extreme Survival & Real Disasters YouTube Shorts topics "
                "(cave diving, Mount Everest/mountain survival, deep-sea accidents, Arctic expeditions, desert/mine rescues). "
                "Format each topic using proven curiosity titles like 'Why Divers Never Enter...', 'How One Mistake Trapped Him...', "
                "or 'The 1912 Ship Trapped in Ice...'. "
                "NEVER use graphic/suppressed words (suicide, corpse, mutilated, gore, died brutally, bloodbath). "
                f"Avoid duplicating these existing topics: {avoid_list}. "
                'Return ONLY a JSON array of objects with keys: "topic", "angle_hook", "category".'
            )
            models_env = os.environ.get("GEMINI_MODELS", "").strip()
            models = [m.strip() for m in models_env.split(",") if m.strip()] if models_env else list(DEFAULT_GEMINI_MODELS)
            for model_name in models:
                try:
                    resp = client.models.generate_content(
                        model=model_name,
                        contents=prompt,
                        config=types.GenerateContentConfig(temperature=0.85, response_mime_type="application/json"),
                    )
                    arr = extract_json_payload(resp.text or "[]")
                    if isinstance(arr, dict):
                        arr = arr.get("topics") or arr.get("items") or []
                    if isinstance(arr, list):
                        for item in arr:
                            if not isinstance(item, dict):
                                continue
                            t = apply_safety_filter(str(item.get("topic") or "").strip())
                            key = normalize_topic_key(t)
                            if t and key and key not in seen:
                                seen.add(key)
                                fresh.append({
                                    "Topic": t,
                                    "Angle / Hook": apply_safety_filter(str(item.get("angle_hook") or item.get("hook") or "").strip()),
                                    "Category": str(item.get("category") or "Extreme Survival").strip(),
                                })
                        if fresh:
                            log(f"Auto-replenished {len(fresh)} survival topics via Gemini ({model_name}).")
                            break
                except Exception as exc:
                    log(f"Topic replenish model {model_name} failed ({exc}); trying next.")
        except Exception as exc:
            log(f"WARN Gemini topic replenish unavailable ({exc}); using curated survival bank.")

    if not fresh:
        for item in CURATED_SURVIVAL_BANK:
            t = apply_safety_filter(item["Topic"])
            key = normalize_topic_key(t)
            if key and key not in seen:
                seen.add(key)
                fresh.append({
                    "Topic": t,
                    "Angle / Hook": apply_safety_filter(item["Angle / Hook"]),
                    "Category": item["Category"],
                })
                if len(fresh) >= count:
                    break
        if not fresh:
            # Recycle with unique angle suffix only if entire curated bank is exhausted and Gemini failed
            idx_num = len(existing_topics) + 1
            base = dict(CURATED_SURVIVAL_BANK[idx_num % len(CURATED_SURVIVAL_BANK)])
            fresh.append({
                "Topic": f"{base['Topic']} — File #{idx_num}",
                "Angle / Hook": base["Angle / Hook"],
                "Category": base["Category"],
            })
        log(f"Auto-replenished {len(fresh)} survival topics from curated bank.")

    return fresh


def auto_replenish_sheet_rows(
    sheets: Any,
    spreadsheet_id: str,
    tab_name: str,
    col_indices: dict[str, int],
    max_existing_sr: int,
    existing_topics: set[str],
    next_row_num: int,
) -> tuple[int, dict[str, str]]:
    """Append fresh non-duplicate survival topics to the Google Sheet and return the first new row."""
    new_topics = generate_survival_topics_for_sheet(existing_topics, count=8)
    max_col = max(col_indices.values()) + 1
    rows_to_append: list[list[str]] = []
    first_dict: dict[str, str] | None = None

    for offset, item in enumerate(new_topics, start=1):
        sr_val = str(max_existing_sr + offset)
        row_dict = {
            "Sr No": sr_val,
            "Topic": item["Topic"],
            "Angle / Hook": item["Angle / Hook"],
            "Category": item["Category"],
            "Status": "Pending",
            "Video URL": "",
            "Upload Date": "",
        }
        if first_dict is None:
            first_dict = row_dict
        arr = [""] * max_col
        for col_name, val in row_dict.items():
            idx = col_indices[col_name]
            arr[idx] = val
        rows_to_append.append(arr)

    sheets.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range=f"'{tab_name}'!A:Z",
        valueInputOption="USER_ENTERED",
        insertDataOption="INSERT_ROWS",
        body={"values": rows_to_append},
    ).execute()
    log(f"Appended {len(rows_to_append)} fresh survival topics to '{tab_name}' starting at row {next_row_num}.")
    assert first_dict is not None
    return next_row_num, first_dict


def fetch_sheet_episode(
    sr_no: str | None,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Read Google Sheet and select target pending survival topic (auto-replenishing if empty)."""
    sheet_id = resolve_spreadsheet_id()
    creds = load_service_account_credentials()
    sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)
    tab_name = get_sheet_tab_name(sheets, sheet_id)
    range_name = f"'{tab_name}'!A:Z"

    resp = sheets.spreadsheets().values().get(
        spreadsheetId=sheet_id,
        range=range_name,
    ).execute()
    rows = resp.get("values", [])

    if not rows:
        headers = list(SHEET_COLUMNS)
        sheets.spreadsheets().values().update(
            spreadsheetId=sheet_id,
            range=f"'{tab_name}'!A1",
            valueInputOption="USER_ENTERED",
            body={"values": [headers]},
        ).execute()
        rows = [headers]

    headers = rows[0]
    col_indices = resolve_column_indices(headers)

    parsed_rows: list[tuple[int, dict[str, str]]] = []
    existing_topics: set[str] = set()
    max_existing_sr = 0

    for row_offset, raw_row in enumerate(rows[1:], start=2):
        row_dict: dict[str, str] = {}
        for col_name, idx in col_indices.items():
            val = raw_row[idx] if idx < len(raw_row) else ""
            row_dict[col_name] = str(val).strip()
        if any(row_dict.get(k) for k in ("Sr No", "Topic", "Angle / Hook")):
            parsed_rows.append((row_offset, row_dict))
            tk = normalize_topic_key(row_dict.get("Topic"))
            if tk:
                existing_topics.add(tk)
            sr_raw = row_dict.get("Sr No", "").strip()
            if sr_raw.isdigit():
                max_existing_sr = max(max_existing_sr, int(sr_raw))

    published_records = load_published_records()
    for rec in published_records:
        for k in ("title", "topic", "sheet_title", "youtube_title"):
            tk = normalize_topic_key(rec.get(k))
            if tk:
                existing_topics.add(tk)

    chosen_row_num = -1
    chosen_row: dict[str, str] | None = None

    if sr_no is not None and str(sr_no).strip() != "":
        target = str(sr_no).strip()
        target_int = target.lstrip("0") or "0"
        for row_num, row_data in parsed_rows:
            val = row_data.get("Sr No", "").strip()
            val_int = val.lstrip("0") or "0"
            if val == target or (val.isdigit() and target.isdigit() and val_int == target_int):
                chosen_row_num = row_num
                chosen_row = row_data
                break
        if chosen_row is None:
            raise RuntimeError(f"Topic with Sr No '{sr_no}' not found in Google Sheet.")
    else:
        preferred_statuses = {"", "pending", "queued", "ready", "todo", "scheduled"}
        skip_statuses = {"published", "done", "skip", "skipped", "archived", "hold"}
        for row_num, row_data in parsed_rows:
            st = row_data.get("Status", "").strip().lower()
            if st in preferred_statuses:
                dup = find_duplicate_published(row_data.get("Sr No"), row_data.get("Topic"), published_records)
                if dup is not None:
                    log(
                        f"[DUPLICATE GUARD] Skipping sheet row {row_num} "
                        f"(Sr No={row_data.get('Sr No')}, Topic={row_data.get('Topic')!r}) — "
                        f"already published (yt={dup.get('youtube_id', '')})."
                    )
                    continue
                chosen_row_num = row_num
                chosen_row = row_data
                break
        if chosen_row is None:
            for row_num, row_data in parsed_rows:
                st = row_data.get("Status", "").strip().lower()
                if st not in skip_statuses:
                    dup = find_duplicate_published(row_data.get("Sr No"), row_data.get("Topic"), published_records)
                    if dup is not None:
                        continue
                    chosen_row_num = row_num
                    chosen_row = row_data
                    break
        if chosen_row is None:
            log("No pending survival rows remain in Google Sheet — auto-replenishing fresh topics!")
            next_row_num = len(rows) + 1
            chosen_row_num, chosen_row = auto_replenish_sheet_rows(
                sheets=sheets,
                spreadsheet_id=sheet_id,
                tab_name=tab_name,
                col_indices=col_indices,
                max_existing_sr=max_existing_sr,
                existing_topics=existing_topics,
                next_row_num=next_row_num,
            )

    sheet_ctx = {
        "service": sheets,
        "spreadsheet_id": sheet_id,
        "tab_name": tab_name,
        "row_num": chosen_row_num,
        "col_indices": col_indices,
    }
    return chosen_row, sheet_ctx


def synthetic_episode(sr_no: str | None = None) -> dict[str, str]:
    """Provide built-in Extreme Survival topics for synthetic/smoke runs."""
    samples = [
        {
            "Sr No": "1",
            "Topic": "Why Divers Never Enter Jacob's Well Past 120 Feet",
            "Angle / Hook": "A narrow underwater cave chimney plunges into zero-visibility silt where one wrong kick seals the exit.",
            "Category": "Cave Diving",
            "Status": "Pending",
            "Video URL": "",
            "Upload Date": "",
        },
        {
            "Sr No": "2",
            "Topic": "How One Mistake Trapped Him 300 Feet Underground",
            "Angle / Hook": "When a North Sea umbilical snapped, freezing pitch-black pressure left under five minutes of reserve gas.",
            "Category": "Deep Sea",
            "Status": "Pending",
            "Video URL": "",
            "Upload Date": "",
        },
        {
            "Sr No": "3",
            "Topic": "The 1912 Ship Trapped in Ice for 10 Months",
            "Angle / Hook": "Pack ice crushed their wooden expedition hull inch by inch 1,000 miles from the nearest rescue ship.",
            "Category": "Arctic Expedition",
            "Status": "Pending",
            "Video URL": "",
            "Upload Date": "",
        },
    ]
    if sr_no:
        for item in samples:
            if item["Sr No"] == str(sr_no).strip():
                return item
        chosen = dict(samples[0])
        chosen["Sr No"] = str(sr_no).strip()
        return chosen
    return samples[0]


def normalize_palette(value: str | None, fallback_text: str = "") -> str:
    text = f"{value or ''} {fallback_text}".strip().lower()
    if value in VALID_PALETTES:
        return str(value)
    if any(k in text for k in ("cave", "well", "karst", "tunnel", "siphon", "limestone")):
        return "cave_diving"
    if any(k in text for k in ("everest", "mountain", "k2", "summit", "avalanche", "ridge", "alpin")):
        return "everest_ridge"
    if any(k in text for k in ("sea", "ocean", "sub", "divers", "diving", "deep", "hull", "shipwreck")):
        return "deep_sea"
    if any(k in text for k in ("arctic", "antarctic", "ice", "polar", "glacier", "ship", "frozen")):
        return "arctic_ice"
    if any(k in text for k in ("desert", "canyon", "boulder", "heat", "utah")):
        return "desert_canyon"
    if any(k in text for k in ("mine", "miner", "shaft", "underground", "collapse")):
        return "underground_mine"
    return "cave_diving"


def normalize_emotion(value: str | None) -> str:
    raw = (value or "").strip().lower()
    if raw in VALID_EMOTIONS:
        return raw
    aliases = {
        "fear": "dread",
        "panic": "urgent",
        "trapped": "claustrophobic",
        "suspense": "tense",
        "escape": "relief",
        "rescue": "relief",
    }
    return aliases.get(raw, "tense")


def normalize_action(value: str | None) -> str:
    raw = (value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if raw in VALID_ACTIONS:
        return raw
    return "push_in"


def normalize_sfx(value: str | None) -> str:
    raw = (value or "").strip().upper()
    if not raw or raw in ("NONE", "NULL"):
        return ""
    if not raw.endswith("!"):
        raw = f"{raw}!"
    return raw if raw in VALID_SFX else "THUD!"


def normalize_caption_badge(value: str | None, fallback: str = "ZERO MARGIN") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9\s'!\-]", "", apply_safety_filter(value or "")).strip().upper()
    words = [w for w in cleaned.split() if w]
    if len(words) < 1:
        words = fallback.upper().split()
    return " ".join(words[:4])


def clean_narration(text: str) -> str:
    cleaned = re.sub(r"\*+[^*]*\*+", "", str(text or ""))
    cleaned = re.sub(r"\[[^\]]*\]", "", cleaned)
    cleaned = apply_safety_filter(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def enforce_word_budget(scenes: list[dict[str, Any]], max_words_per_scene: int = 12) -> list[dict[str, Any]]:
    """Keep narration razor-tight (~8-12 words per scene, 55-70 total words)."""
    for idx, scene in enumerate(scenes):
        words = clean_narration(scene["narration"]).split()
        if len(words) > max_words_per_scene:
            trimmed = words[:max_words_per_scene]
            last = trimmed[-1].rstrip(",;:")
            if last and last[-1] not in ".!?—":
                last += "."
            trimmed[-1] = last
            scene["narration"] = " ".join(trimmed)
        else:
            scene["narration"] = " ".join(words)
        scene["sceneIndex"] = idx
    return scenes


def has_slow_opener(text: str) -> bool:
    low = clean_narration(text).lower().lstrip("\"'` ")
    return any(low.startswith(op) for op in FORBIDDEN_SLOW_OPENERS)


def has_outro_cta(text: str) -> bool:
    low = clean_narration(text).lower()
    return any(bad in low for bad in FORBIDDEN_OUTRO_CTAS)


def format_youtube_title(raw_title: str, fallback_topic: str) -> str:
    """Return a punchy high-CTR US curiosity survival title under 70 chars (reach-safe)."""
    candidate = apply_safety_filter(str(raw_title or "").strip())
    candidate = re.sub(r"\s*#shorts\b", "", candidate, flags=re.IGNORECASE)
    candidate = re.sub(r"\s*\|\s*.*$", "", candidate)
    candidate = re.sub(r"\s+", " ", candidate).strip(" |:-")
    if not candidate:
        candidate = apply_safety_filter(re.sub(r"\s*#shorts\b", "", str(fallback_topic or "How One Mistake Trapped Him"), flags=re.IGNORECASE).strip())
    if len(candidate) > 68:
        trimmed = candidate[:68].rsplit(" ", 1)[0].strip(" ,:-;")
        candidate = trimmed if len(trimmed) >= 18 else candidate[:68].strip()
    return candidate or "Why Divers Never Enter This Cave"


def format_youtube_description(raw_desc: str, topic: str, angle: str, category: str) -> str:
    """Concise, reach-safe US survival documentary description with clean hashtags."""
    desc = apply_safety_filter(str(raw_desc or "").strip())
    if not desc:
        desc = (
            f"{topic}. {angle}\n\n"
            f"Real extreme-environment survival & engineering breakdown from Zero Margin ({category})."
        )
    missing = [h for h in SURVIVAL_HASHTAGS if h.lower() not in desc.lower()]
    if missing:
        desc = f"{desc.rstrip()}\n\n{' '.join(missing)}"
    return desc[:4900]


def format_hook_flash(raw_hook: str, title: str) -> str:
    """2-3 bold uppercase words for Frame-1 flash (0.0s - 2.0s)."""
    cleaned = re.sub(r"[^A-Za-z0-9\s'!\-]", " ", apply_safety_filter(str(raw_hook or ""))).strip()
    words = [w for w in cleaned.split() if w]
    if 2 <= len(words) <= 3:
        return " ".join(words).upper()
    if len(words) > 3:
        return " ".join(words[:3]).upper()
    title_words = [
        w for w in re.sub(r"[^A-Za-z0-9\s'!\-]", " ", title).split()
        if w.lower() not in {"the", "and", "of", "in", "a", "an", "for", "to", "with"}
    ]
    chosen = title_words[:3] if len(title_words) >= 2 else ["ZERO", "MARGIN"]
    return " ".join(chosen).upper()


def synthesize_unique_survival_prompt(
    idx: int,
    narration: str,
    palette: str,
    used_prompts: set[str],
) -> str:
    env_map = {
        "cave_diving": "tight flooded limestone underwater cave tunnel with swirling silt and a lone diver's headlamp beam cutting through murky darkness",
        "everest_ridge": "treacherous knife-edge Himalayan snow ridge at twilight with whipping spindrift blizzard and dramatic headlamp glow",
        "deep_sea": "crushing pitch-black North Sea ocean floor beside a steel diving bell and glowing amber floodlights reflecting off drifting silt",
        "arctic_ice": "jagged towering Antarctic sea-ice slabs squeezing a wooden expedition ship hull beneath a stormy steel-grey sky",
        "desert_canyon": "narrow sandstone slot canyon deep underground with dramatic vertical light shaft and wedged boulder",
        "underground_mine": "claustrophobic collapsed subterranean rock tunnel lit by a flickering helmet spotlight and drifting dust",
    }
    angles = (
        "dramatic low-angle cinematic documentary shot",
        "claustrophobic over-the-shoulder perspective",
        "tense wide establishing shot",
        "macro high-contrast detail shot of equipment gauges and pressure",
        "sweeping aerial extreme-environment shot",
        "tight suspenseful flashlight-beam reveal shot",
        "gritty dramatic pull-back shot",
    )
    env = env_map.get(palette, env_map["cave_diving"])
    angle = angles[idx % len(angles)]
    snippet = clean_narration(narration).rstrip(".!?—")
    candidate = f"{angle}, {env}, {snippet}"
    norm = re.sub(r"[^a-z0-9]+", " ", candidate.lower()).strip()
    if norm in used_prompts:
        candidate = f"{candidate}, camera beat {idx + 1}"
    used_prompts.add(re.sub(r"[^a-z0-9]+", " ", candidate.lower()).strip())
    return candidate


def build_deterministic_story(episode: dict[str, str]) -> dict[str, Any]:
    """Tight 7-shot (~58-66 words, 22-28s) Zero Margin survival script with brutal 0-2s hook and seamless loop."""
    topic = apply_safety_filter(episode.get("Topic") or "How One Mistake Trapped Him 300 Feet Underground")
    angle = apply_safety_filter(episode.get("Angle / Hook") or "Extreme pressure, zero visibility, and seconds of reserve oxygen left zero room for error.")
    category = str(episode.get("Category") or "Extreme Survival").strip()
    palette = normalize_palette(category, f"{topic} {angle}")

    short_angle = " ".join(angle.rstrip(".").split()[:9])
    scenes = [
        {
            "sceneIndex": 0,
            "narration": "Three hundred feet below freezing darkness, his only air line snapped cleanly.",
            "emotion": "dread",
            "action_preset": "shake_impact",
            "bg_setting": palette,
            "visual_prompt": f"Extreme tension documentary shot, volumetric headlamp cutting through murky darkness, sudden snapped safety line swirling in dust or silt ({palette.replace('_', ' ')})",
            "caption_badge": "ZERO AIR",
            "sfx_cue": "BOOM!",
        },
        {
            "sceneIndex": 1,
            "narration": f"That single {category.lower()} failure left zero room for error.",
            "emotion": "tense",
            "action_preset": "push_in",
            "bg_setting": palette,
            "visual_prompt": synthesize_unique_survival_prompt(1, topic, palette, set()),
            "caption_badge": "NO MARGIN",
            "sfx_cue": "WHOOSH!",
        },
        {
            "sceneIndex": 2,
            "narration": f"{short_angle}.",
            "emotion": "claustrophobic",
            "action_preset": "drift_left",
            "bg_setting": palette,
            "visual_prompt": synthesize_unique_survival_prompt(2, angle, palette, set()),
            "caption_badge": "TRAPPED",
            "sfx_cue": "HEARTBEAT!",
        },
        {
            "sceneIndex": 3,
            "narration": "Every gauge dropped toward zero while light vanished completely.",
            "emotion": "urgent",
            "action_preset": "push_in",
            "bg_setting": palette,
            "visual_prompt": "Macro cinematic close-up of a cracked glowing pressure gauge dropping rapidly into red zone under flickering cold spotlight beam and frost",
            "caption_badge": "RED ZONE",
            "sfx_cue": "PING!",
        },
        {
            "sceneIndex": 4,
            "narration": "Panic would burn twice the oxygen in under ninety seconds.",
            "emotion": "dread",
            "action_preset": "drift_right",
            "bg_setting": palette,
            "visual_prompt": "Claustrophobic silhouette illuminated by a single amber helmet lamp inside tight jagged walls, heavy mist and breath condensation in freezing dark",
            "caption_badge": "90 SECONDS",
            "sfx_cue": "THUD!",
        },
        {
            "sceneIndex": 5,
            "narration": "Forced into pitch silence, rescue hinged on one dying beacon.",
            "emotion": "tense",
            "action_preset": "pull_back",
            "bg_setting": palette,
            "visual_prompt": "Dramatic wide documentary view showing a tiny solitary blinking amber beacon glowing against overwhelming dark rock or deep ocean abyss",
            "caption_badge": "ONE BEACON",
            "sfx_cue": "PING!",
        },
        {
            "sceneIndex": 6,
            "narration": "That impossible narrow escape is the exact reason why—",
            "emotion": "relief",
            "action_preset": "push_in",
            "bg_setting": palette,
            "visual_prompt": "Bright piercing rescue spotlight beams bursting downward through freezing dark mist toward the tiny lone explorer below, high contrast documentary realism",
            "caption_badge": "RESCUE BEAM",
            "sfx_cue": "SNAP!",
        },
    ]

    scenes = enforce_word_budget(scenes, max_words_per_scene=12)
    yt_title = format_youtube_title(topic, topic)
    yt_desc = format_youtube_description("", yt_title, angle, category)
    hook_flash = format_hook_flash("", yt_title)
    tags = [
        "Zero Margin",
        "extreme survival",
        "true survival story",
        "disaster breakdown",
        "cave diving",
        "deep sea survival",
        "shorts",
        category.lower(),
    ]
    return {
        "sr_no": episode.get("Sr No", ""),
        "series": category,
        "title": topic,
        "moral": "",
        "theme_palette": palette,
        "thumbnail_hook": hook_flash,
        "scenes": scenes,
        "youtube_title": yt_title,
        "youtube_description": yt_desc,
        "tags": tags,
        "generator": "deterministic_survival_fallback",
    }


def validate_and_normalize_story(
    raw_story: dict[str, Any],
    episode: dict[str, str],
    generator_name: str,
) -> dict[str, Any]:
    """Validate LLM story JSON into strict 6-9 shot, 55-70 word (22-28s) Zero Margin schema."""
    if not isinstance(raw_story, dict):
        raise ValueError("Story payload is not a JSON object.")

    raw_scenes = raw_story.get("scenes")
    if not isinstance(raw_scenes, list) or len(raw_scenes) < 6:
        raise ValueError("Story must contain at least 6 scenes.")

    title = apply_safety_filter(str(raw_story.get("title") or episode.get("Topic") or "How One Mistake Trapped Him").strip())
    angle = apply_safety_filter(str(episode.get("Angle / Hook") or "").strip())
    category = str(episode.get("Category") or raw_story.get("category") or "Extreme Survival").strip()
    palette = normalize_palette(raw_story.get("theme_palette"), f"{category} {title}")

    used_prompts: set[str] = set()
    normalized_scenes: list[dict[str, Any]] = []
    for sc in raw_scenes[:9]:
        if not isinstance(sc, dict):
            continue
        narration = clean_narration(str(sc.get("narration", "")))
        if not narration:
            continue
        # Drop any trailing outro/CTA scene if LLM emitted one.
        if has_outro_cta(narration):
            continue
        emotion = normalize_emotion(sc.get("emotion"))
        bg_setting = normalize_palette(sc.get("bg_setting"), palette)

        raw_vp = clean_narration(str(sc.get("visual_prompt") or sc.get("scene_description") or ""))
        vp_norm = re.sub(r"[^a-z0-9]+", " ", raw_vp.lower()).strip()
        if len(raw_vp) < 25 or vp_norm in used_prompts:
            visual_prompt = synthesize_unique_survival_prompt(len(normalized_scenes), narration, bg_setting, used_prompts)
        else:
            visual_prompt = raw_vp
            used_prompts.add(vp_norm)

        normalized_scenes.append(
            {
                "sceneIndex": len(normalized_scenes),
                "narration": narration,
                "character_key": "explorer",
                "emotion": emotion,
                "action_preset": normalize_action(sc.get("action_preset")),
                "bg_setting": bg_setting,
                "visual_prompt": visual_prompt,
                "caption_badge": normalize_caption_badge(sc.get("caption_badge"), "ZERO MARGIN"),
                "sfx_cue": normalize_sfx(sc.get("sfx_cue")),
            }
        )

    if len(normalized_scenes) < 6:
        raise ValueError(f"Normalized scene count {len(normalized_scenes)} below minimum 6.")

    # Guard against slow intro on Shot 0.
    if has_slow_opener(normalized_scenes[0]["narration"]):
        fb = build_deterministic_story(episode)
        normalized_scenes[0]["narration"] = fb["scenes"][0]["narration"]

    normalized_scenes = enforce_word_budget(normalized_scenes, max_words_per_scene=12)
    total_words = sum(len(s["narration"].split()) for s in normalized_scenes)
    if total_words < 48 or total_words > 78:
        raise ValueError(f"Story total word count {total_words} outside strict 22-28s target range (48-78).")

    yt_title = format_youtube_title(raw_story.get("youtube_title") or title, title)
    yt_desc = format_youtube_description(raw_story.get("youtube_description") or "", yt_title, angle, category)
    thumb_hook = format_hook_flash(raw_story.get("thumbnail_hook") or "", yt_title)

    raw_tags = raw_story.get("tags") or []
    tags: list[str] = []
    total_tag_chars = 0
    if isinstance(raw_tags, list):
        for t in raw_tags:
            tag = apply_safety_filter(str(t).strip())
            if tag and tag not in tags and total_tag_chars + len(tag) + 2 < 460:
                tags.append(tag)
                total_tag_chars += len(tag) + 2
    if not tags:
        tags = ["Zero Margin", "extreme survival", "true survival story", "cave diving", "deep sea", "shorts"]

    return {
        "sr_no": episode.get("Sr No", ""),
        "series": category,
        "title": title,
        "moral": "",
        "theme_palette": palette,
        "thumbnail_hook": thumb_hook,
        "scenes": normalized_scenes,
        "youtube_title": yt_title,
        "youtube_description": yt_desc,
        "tags": tags,
        "generator": generator_name,
    }


def generate_story_with_gemini(episode: dict[str, str]) -> dict[str, Any]:
    """Generate a tight 55-70 word Zero Margin US Extreme Survival Short script via Gemini."""
    api_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    if not api_key:
        log("No GEMINI_API_KEY set; using deterministic survival story builder.")
        return build_deterministic_story(episode)

    try:
        from google import genai
        from google.genai import types
    except Exception as exc:
        log(f"google-genai import failed ({exc}); using deterministic survival story builder.")
        return build_deterministic_story(episode)

    client = genai.Client(api_key=api_key)
    prompt = f"""
You are the lead documentary writer and retention director for "Zero Margin", a US adult YouTube Shorts channel covering Extreme Survival & Real Disasters (cave diving, Mount Everest, deep-sea accidents, Arctic expeditions, narrow rescues).

TOPIC BRIEF:
- Topic: {episode.get('Topic', '')}
- Angle / Hook: {episode.get('Angle / Hook', '')}
- Category: {episode.get('Category', 'Extreme Survival')}

STRICT RETENTION, REACH-SAFETY & JSON RULES:
1. Return ONLY valid JSON with exact top-level keys:
   "title", "category", "theme_palette", "thumbnail_hook", "scenes", "youtube_title", "youtube_description", "tags"
2. "theme_palette" MUST be one of:
   "cave_diving", "everest_ridge", "deep_sea", "arctic_ice", "desert_canyon", "underground_mine"
3. STRICT WORD COUNT & PACING:
   - Write 7 to 8 ultra-crisp scenes totaling STRICTLY 55 to 70 spoken words (~22 to 28 seconds runtime).
   - Keep each scene narration to 7 to 11 words (~2.5 to 3.5s per cut).
4. BRUTAL 0-2 SECOND HOOK (sceneIndex 0):
   - Line 1 MUST be an immediate 10 to 12 word fear/curiosity hook dropped straight mid-crisis.
   - Zero slow intros, zero "In this video", zero "Once upon a time", zero background setup.
5. NO OUTRO / NO CTA (STRICT):
   - NEVER include any outro, wrap-up, summary, or "subscribe/follow/comment" CTA.
   - End abruptly on the final twist/survival fact OR end with an em-dash `—` that loops seamlessly right back into sceneIndex 0.
6. YOUTUBE REACH-SAFETY FILTER (CRITICAL):
   - NEVER use suppressed graphic words: "suicide", "corpse", "mutilated", "gore", "died brutally", "bloodbath", "dismembered", "decapitated", "slaughtered", "self-harm".
   - Frame stories strictly around survival, rescue, narrow escapes, physics of extreme environments, and critical mistakes.
7. LOCKED HIGH-CTR US TITLE FORMATS (`youtube_title`, under 65 chars):
   - Use formats like: "Why Divers Never Enter This Cave...", "How One Mistake Trapped Him 300 Feet Underground...", "The 1912 Ship Trapped in Ice for 10 Months..."
8. CINEMATIC VISUAL PROMPTS:
   - Every scene needs a unique, dark, claustrophobic, hyper-realistic documentary `visual_prompt` (20-35 words) describing volumetric headlamp/spotlight beams, extreme environment physics, gritty atmospheric particles, and dramatic camera angles. Zero cartoon/3D-kids aesthetics.
9. Each scene object MUST have keys:
   "sceneIndex", "narration", "visual_prompt", "emotion" ("tense"|"urgent"|"claustrophobic"|"dread"|"relief"), "action_preset" ("push_in"|"pull_back"|"drift_left"|"drift_right"|"shake_impact"), "bg_setting", "caption_badge" (2-3 uppercase words), "sfx_cue" ("BOOM!"|"THUD!"|"HEARTBEAT!"|"WHOOSH!"|"PING!"|"SNAP!"|"").
10. "thumbnail_hook": 2 to 3 bold uppercase words for the Frame-1 flash (e.g., "ZERO OXYGEN LEFT", "TRAPPED 300FT DOWN").
11. "youtube_description": 2 crisp documentary sentences + hashtags `#survival #truestory #cavediving #deepsea #shorts`.
""".strip()

    models_env = os.environ.get("GEMINI_MODELS", "").strip()
    models = [m.strip() for m in models_env.split(",") if m.strip()] if models_env else list(DEFAULT_GEMINI_MODELS)

    for model_name in models:
        cur_prompt = prompt
        for attempt in range(1, 3):
            try:
                log(f"Generating Zero Margin survival script with {model_name} (attempt {attempt}/2)...")
                response = client.models.generate_content(
                    model=model_name,
                    contents=cur_prompt,
                    config=types.GenerateContentConfig(
                        temperature=0.75,
                        response_mime_type="application/json",
                    ),
                )
                parsed = extract_json_payload(response.text or "")
                story = validate_and_normalize_story(parsed, episode, model_name)
                total_w = sum(len(s["narration"].split()) for s in story["scenes"])
                log(f"Gemini ({model_name}) generated {len(story['scenes'])} shots ({total_w} words).")
                return story
            except Exception as exc:
                err_str = str(exc)
                if "404" in err_str.upper() or "NOT_FOUND" in err_str.upper():
                    log(f"Gemini model {model_name} unavailable (404/NOT_FOUND); trying next.")
                    break
                log(f"Gemini model {model_name} attempt {attempt} failed ({exc}).")
                if attempt == 1:
                    cur_prompt = (
                        f"{prompt}\n\n"
                        f"CRITICAL RETRY NOTE: Previous output failed validation ({err_str}). "
                        "Output 7 scenes totaling STRICTLY 55-70 spoken words with ZERO outro/CTA."
                    )

    log("All Gemini models unavailable; falling back to deterministic survival story builder.")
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
    if duration < 18.0 or duration > 34.0:
        raise RuntimeError(f"Video duration {duration:.2f}s outside expected tight Shorts range (18-34s).")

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
    # Allow Zero Margin or its pre-rename legacy channel name so uploads never break during rename.
    allowed = {expected_name.strip().lower(), DEFAULT_CHANNEL_NAME.lower(), "wondertale kids"}
    if actual_name.lower() not in allowed:
        raise RuntimeError(
            f"Channel mismatch! Expected '{expected_name}', but authenticated channel is '{actual_name}'."
        )
    if actual_name.lower() != expected_name.strip().lower():
        log(f"INFO Authenticated channel title is '{actual_name}' (target brand: '{expected_name}').")
    else:
        log(f"Verified YouTube channel: '{actual_name}'")
    return actual_name


def upload_video_with_retry(
    youtube: Any,
    script: dict[str, Any],
    privacy_status: str,
) -> str:
    # Hard-enforce Not Made for Kids so Shorts feed discovery & comments remain unlocked.
    made_for_kids = False
    category_id = os.environ.get("YOUTUBE_CATEGORY_ID", DEFAULT_CATEGORY_ID).strip() or DEFAULT_CATEGORY_ID
    yt_title = format_youtube_title(script.get("youtube_title", ""), script.get("title", "Why Divers Never Enter This Cave"))
    yt_desc = format_youtube_description(
        script.get("youtube_description", ""),
        script.get("title", yt_title),
        "",
        script.get("series", "Extreme Survival"),
    )
    safe_tags = [apply_safety_filter(str(t)) for t in (script.get("tags") or []) if str(t).strip()]
    log(
        f"Uploading Zero Margin Short: title={yt_title!r} ({len(yt_title)} chars), "
        f"categoryId={category_id}, madeForKids={made_for_kids}, lang=en-US, privacy={privacy_status}"
    )
    body = {
        "snippet": {
            "title": yt_title,
            "description": yt_desc[:5000],
            "tags": safe_tags[:15],
            "categoryId": category_id,
            "defaultLanguage": "en-US",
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
    category_name: str,
    privacy_status: str,
) -> tuple[str, str]:
    clean_cat = (category_name or "Extreme Survival").strip()
    playlist_title = f"{clean_cat} — Zero Margin"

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
                    f"Real-world extreme survival & disaster documentaries from '{clean_cat}' on Zero Margin."
                ),
                "defaultLanguage": "en-US",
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
        "Video URL": video_url,
        "Upload Date": published_at,
    }
    data_payload = []
    for col_name, val in updates.items():
        if col_name not in cols:
            continue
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
    log(f"Updated Google Sheet row {row_num} as Published (video_id={video_id}).")


def count_published_today() -> int:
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
    if args.sr_no is not None and str(args.sr_no).strip() != "":
        return True
    if is_truthy(os.environ.get("UNLIMITED_UPLOADS")) or is_truthy(os.environ.get("MANUAL_RUN")):
        return True
    if os.environ.get("GITHUB_EVENT_NAME", "").strip().lower() == "workflow_dispatch":
        return True
    return False


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Zero Margin — US Extreme Survival Shorts orchestrator")
    parser.add_argument("--sr-no", default=None, help="Specific topic Sr No to process")
    parser.add_argument("--dry-run", action="store_true", help="Render & validate without uploading")
    parser.add_argument(
        "--synthetic",
        action="store_true",
        help="Use synthetic survival topic & deterministic script (implies no live upload/sheet write)",
    )
    parser.add_argument(
        "--allow-placeholder",
        action="store_true",
        help="Allow placeholder topic if Google Sheets credentials are unavailable",
    )
    parser.add_argument(
        "--offline-smoke",
        action="store_true",
        help="Full offline smoke test (synthetic script + synthetic audio + render + validation)",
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
        log(f"Loaded synthetic survival topic Sr No {episode.get('Sr No')}: {episode.get('Topic')}")
    else:
        try:
            episode, sheet_ctx = fetch_sheet_episode(args.sr_no)
            log(f"Loaded Sheet topic Sr No {episode.get('Sr No')}: {episode.get('Topic')}")
        except Exception as exc:
            if args.allow_placeholder:
                log(f"Google Sheets unavailable ({exc}); --allow-placeholder active, using synthetic topic.")
                episode = synthetic_episode(args.sr_no)
                dry_run = True
            else:
                raise

    if not dry_run:
        dup_before = find_duplicate_published(episode.get("Sr No"), episode.get("Topic"))
        if dup_before is not None:
            log(
                f"[DUPLICATE GUARD] Topic Sr No {episode.get('Sr No')!r} "
                f"({episode.get('Topic')!r}) is already published (yt={dup_before.get('youtube_id', '')}). Skipping."
            )
            return 0

    if use_synthetic:
        story = build_deterministic_story(episode)
    else:
        story = generate_story_with_gemini(episode)

    SCRIPT_PATH.write_text(json.dumps(story, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log(f"Wrote survival script to {SCRIPT_PATH}")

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

    dup_pre_upload = (
        find_duplicate_published(story.get("sr_no"), story.get("title"))
        or find_duplicate_published(episode.get("Sr No"), episode.get("Topic"))
    )
    if dup_pre_upload is not None:
        raise RuntimeError(
            f"[DUPLICATE GUARD] Refusing duplicate YouTube upload for Sr No {story.get('sr_no')!r} "
            f"({story.get('title')!r}); already exists in published.json (yt={dup_pre_upload.get('youtube_id', '')})."
        )

    expected_channel = os.environ.get("EXPECTED_CHANNEL_NAME", DEFAULT_CHANNEL_NAME).strip() or DEFAULT_CHANNEL_NAME
    youtube = build_youtube_client()
    verify_youtube_channel(youtube, expected_channel)

    video_id = upload_video_with_retry(youtube, story, privacy_status)
    upload_custom_thumbnail(youtube, video_id)

    playlist_id, playlist_title = find_or_create_series_playlist(
        youtube,
        story.get("series", "Extreme Survival"),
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
            "sheet_title": episode.get("Topic", ""),
            "youtube_title": story.get("youtube_title", ""),
            "youtube_id": video_id,
            "youtube_url": video_url,
            "playlist_id": playlist_id,
            "playlist_title": playlist_title,
            "privacy_status": privacy_status,
            "published_at": published_at,
        }
    )
    log(f"Success! Published Zero Margin Short: {video_url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
