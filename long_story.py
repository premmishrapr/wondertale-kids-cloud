#!/usr/bin/env python3
"""WonderTale Kids — 16:9 Long-Format Kids Moral Story Pipeline (2x/Week US Peak)."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import orchestrate as orch

ROOT_DIR = Path(__file__).resolve().parent
DATA_DIR = ROOT_DIR / "data"
AUDIO_DIR = ROOT_DIR / "audio"
OUTPUT_DIR = ROOT_DIR / "output"
PUBLISHED_LONG_PATH = ROOT_DIR / "published_long.json"

LONG_SCRIPT_PATH = DATA_DIR / "long_script.json"
LONG_LINES_PATH = DATA_DIR / "lines.json"
LONG_MANIFEST_PATH = DATA_DIR / "long_assets_manifest.json"
LONG_AUDIO_PATH = AUDIO_DIR / "mix.m4a"
LONG_VIDEO_PATH = OUTPUT_DIR / "long_story.mp4"
LONG_THUMB_PATH = OUTPUT_DIR / "long_thumbnail.jpg"
LONG_COMPOSITOR_PATH = ROOT_DIR / "long_compositor.html"

CHARACTER_NAMES = {
    "fox_cub": "Rusty Fox",
    "little_bear": "Barnaby Bear",
    "wise_owl": "Wise Owl",
    "sunny_bunny": "Sunny Bunny",
    "star_buddy": "Star Buddy",
}

CHARACTER_VISUALS = {
    "fox_cub": "cute little orange fox cub with fluffy white-tipped tail and big expressive amber eyes",
    "little_bear": "adorable fluffy brown bear cub with soft rounded ears and warm friendly smile",
    "wise_owl": "charming round wise owl with fluffy cream-and-chestnut feathers and bright golden eyes",
    "sunny_bunny": "sweet fluffy cream-white bunny with tall soft ears and rosy cheeks",
    "star_buddy": "magical cute glowing golden star companion with big twinkling eyes and tiny adventure boots",
}


def extract_json_payload(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if m:
            return json.loads(m.group(0))
        raise

CURATED_LONG_STORIES = [
    {
        "id": "long_barnaby_moonlight_lantern",
        "series": "Starlight Friends",
        "title": "Barnaby Bear and the Lost Moonlight Lantern",
        "moral": "True courage means helping a friend even when the woods feel dark",
        "palette": "starry_night",
        "hero": "little_bear",
        "friend": "star_buddy",
        "mentor": "wise_owl",
        "hook": "THE LOST MOON LANTERN",
    },
    {
        "id": "long_rusty_fox_rainbow_bridge",
        "series": "Meadow Tales",
        "title": "Rusty Fox and the Secret of the Rainbow Bridge",
        "moral": "Listening carefully and sharing ideas solves the biggest puzzles",
        "palette": "sunny_meadow",
        "hero": "fox_cub",
        "friend": "sunny_bunny",
        "mentor": "wise_owl",
        "hook": "SECRET RAINBOW BRIDGE",
    },
    {
        "id": "long_sunny_bunny_whispering_tree",
        "series": "Cozy Hollow",
        "title": "Sunny Bunny and the Whispering Wishing Tree",
        "moral": "Patience and kindness grow the brightest magic of all",
        "palette": "magic_woods",
        "hero": "sunny_bunny",
        "friend": "little_bear",
        "mentor": "wise_owl",
        "hook": "THE WISHING TREE SECRET",
    },
    {
        "id": "long_star_buddy_cloud_castle",
        "series": "Starlight Friends",
        "title": "Star Buddy and the Forgotten Cloud Castle",
        "moral": "Every small act of kindness lights up someone else's sky",
        "palette": "cozy_cottage",
        "hero": "star_buddy",
        "friend": "fox_cub",
        "mentor": "wise_owl",
        "hook": "FORGOTTEN CLOUD CASTLE",
    },
]


def load_published_long() -> dict[str, Any]:
    if PUBLISHED_LONG_PATH.is_file():
        try:
            data = json.loads(PUBLISHED_LONG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("published_ids", [])
                data.setdefault("uploads", [])
                return data
        except Exception:
            pass
    return {"published_ids": [], "uploads": []}


def save_published_long(record: dict[str, Any]) -> None:
    PUBLISHED_LONG_PATH.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def pick_next_long_story(pub_record: dict[str, Any], forced_id: str = "") -> dict[str, Any]:
    done = set(pub_record.get("published_ids") or [])
    if forced_id:
        for item in CURATED_LONG_STORIES:
            if item["id"] == forced_id:
                return item
    for item in CURATED_LONG_STORIES:
        if item["id"] not in done:
            return item
    idx = len(pub_record.get("uploads") or []) % len(CURATED_LONG_STORIES)
    base = dict(CURATED_LONG_STORIES[idx])
    base["id"] = f"{base['id']}_ep{len(pub_record.get('uploads') or []) + 1}"
    return base


def build_fallback_long_story(spec: dict[str, Any]) -> dict[str, Any]:
    title = spec["title"]
    series = spec["series"]
    moral = spec["moral"]
    palette = spec["palette"]
    hero = spec["hero"]
    friend = spec["friend"]
    mentor = spec["mentor"]
    h_name = CHARACTER_NAMES.get(hero, "Barnaby Bear")
    f_name = CHARACTER_NAMES.get(friend, "Star Buddy")
    m_name = CHARACTER_NAMES.get(mentor, "Wise Owl")
    h_vis = CHARACTER_VISUALS.get(hero, "adorable 3D Pixar-style animal hero")
    f_vis = CHARACTER_VISUALS.get(friend, "cute 3D Pixar-style animal companion")
    m_vis = CHARACTER_VISUALS.get(mentor, "warm wise 3D Pixar-style owl")

    beats = [
        (hero, "curious", f"Wait—why did every lantern in {series} flicker out right before bedtime?", f"Wide cinematic shot of {h_vis} standing in a cozy glowing woodland clearing as warm lanterns flicker out one by one under twilight stars", "THE MYSTERY BEGINS"),
        (hero, "surprised", f"{h_name} gasped softly as a tiny golden map drifted onto the mossy doorstep.", f"Medium close-up of {h_vis} looking amazed at a glowing golden parchment map floating gently onto a mossy forest doorstep", "A GOLDEN CLUE"),
        (friend, "curious", f"Just then, {f_name} hurried up the winding path with a worried little squeak.", f"Dynamic wide shot of {f_vis} running along a flower-lined cobblestone trail under warm sunset rays toward the cozy cottage", "A FRIEND IN NEED"),
        (friend, "caring", f"'The magic light is missing,' {f_name} whispered, 'and the forest paths are turning dark!'", f"Two-shot of {h_vis} and {f_vis} talking earnestly together beneath tall enchanted trees with soft twilight mist", "THE URGENT QUEST"),
        (hero, "determined", f"{h_name} took a deep, brave breath and tucked the golden map into a tiny satchel.", f"Heroic low-angle shot of {h_vis} smiling bravely with a tiny adventure satchel strapped over one shoulder", "BRAVE HEART"),
        (mentor, "caring", f"High in the silver oak, {m_name} blinked kindly and pointed toward Whispering Valley.", f"Warm cinematic shot of {m_vis} perched on a lantern-lit oak branch pointing a feathery wing toward a distant glowing valley", "WISE ADVICE"),
        (hero, "curious", f"Together, the two friends tiptoed across stepping stones sparkling over a crystal brook.", f"Sweeping wide adventure shot of {h_vis} and {f_vis} hopping carefully across glowing river stones in a magical woodland stream", "CRYSTAL BROOK"),
        (friend, "surprised", f"Suddenly, a playful gust of wind swirled colorful leaves all around their path!", f"Dynamic action frame of autumn and emerald leaves swirling playfully in golden air as {h_vis} and {f_vis} shield their eyes laughing", "SWIRLING WIND"),
        (hero, "caring", f"When {f_name} stumbled on a root, {h_name} reached out right away to help.", f"Heartwarming storybook shot of {h_vis} gently helping {f_vis} stand up on a soft mossy trail bathed in warm golden sunbeams", "HELPING PAWS"),
        (mentor, "happy", f"Ahead stood an ancient stone arch covered in glowing wildflowers and friendly fireflies.", f"Grand wide shot of an enchanted mossy stone archway covered in luminescent flowers and dancing golden fireflies", "THE HIDDEN ARCH"),
        (hero, "determined", f"Working side by side, they turned the silver star dial until the arch clicked open.", f"Close-up action shot of {h_vis} and {f_vis} pushing a glowing carved stone star wheel together as warm magic light beams out", "TOGETHER WE CAN"),
        (friend, "happy", f"Inside, the lost light floated safely in a crystal dome, waiting for kind hearts to find it!", f"Magical wide interior shot of a radiant floating golden lantern inside a shimmering crystal cavern filled with soft pastel glow", "THE TREASURE FOUND"),
        (hero, "happy", f"With a joyful cheer, they carried the warm glow back home across the starry meadow.", f"Sweeping wide shot of {h_vis} and {f_vis} walking proudly home holding a glowing golden lantern lighting up the starry meadow", "LIGHT RETURNS"),
        (hero, "happy", f"Remember, friend: {moral.lower()}. Goodnight, little dreamer!", f"Cozy heartwarming wide celebration shot of {h_vis}, {f_vis}, and {m_vis} smiling together under twinkling stars and warm cottage lanterns", "SWEET DREAMS"),
    ]

    scenes = []
    for idx, (char_k, emo, narr, vis, badge) in enumerate(beats):
        scenes.append({
            "sceneIndex": idx,
            "narration": narr,
            "visual_prompt": vis,
            "character_key": char_k,
            "emotion": emo,
            "action_preset": "bounce_talk",
            "bg_setting": palette,
            "caption_badge": badge,
            "sfx_cue": "",
        })

    return {
        "sr_no": spec["id"],
        "series": series,
        "title": title,
        "moral": moral,
        "theme_palette": palette,
        "thumbnail_hook": spec["hook"],
        "scenes": scenes,
        "youtube_title": f"{title} | Bedtime Moral Story for Kids",
        "youtube_description": (
            f"Join {h_name} and {f_name} in '{title}' — a cozy 3D animated bedtime & moral adventure story for kids and families! "
            f"Moral of the story: {moral}.\n\n"
            "#WonderTaleKids #KidsStories #BedtimeStories #MoralStories #3DAnimation #KidsStorytime"
        ),
        "tags": [
            "WonderTale Kids",
            "bedtime stories for kids",
            "kids moral stories",
            "3D animated kids story",
            "children bedtime story",
            "stories for kids in English",
            series,
        ],
    }


def generate_long_story_with_gemini(spec: dict[str, Any]) -> dict[str, Any]:
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        orch.log("No GEMINI_API_KEY set; using curated 14-chapter long story.")
        return build_fallback_long_story(spec)

    try:
        from google import genai
        from google.genai import types
    except Exception:
        return build_fallback_long_story(spec)

    client = genai.Client(api_key=api_key)
    prompt = f"""
You are the head 3D Pixar-style children's storybook writer for "WonderTale Kids" (US English family audience).
Write a warm, engaging, 100% child-safe 14-chapter 16:9 Long-Form Bedtime/Adventure Story (~2.5 to 3.5 minutes spoken).

Story Brief:
- Series: {spec['series']}
- Title: {spec['title']}
- Moral: {spec['moral']}
- Hero: {spec['hero']}, Friend: {spec['friend']}, Mentor: {spec['mentor']}
- Palette: {spec['palette']}

RULES:
1. Return ONLY valid JSON with keys: "title", "moral", "theme_palette", "thumbnail_hook", "scenes", "youtube_title", "youtube_description", "tags".
2. "scenes" MUST contain EXACTLY 14 distinct scene objects (sceneIndex 0..13).
3. Each scene narration MUST be 22 to 32 spoken words (rich, cozy US English storytelling, easy for kids aged 4-9). Scene 0 MUST start with an immediate curiosity hook!
4. Each scene MUST have a unique widescreen 16:9 "visual_prompt" (20-35 words) describing the 3D Pixar-style characters, setting, action, and lighting.
5. Each scene keys: "sceneIndex", "narration", "visual_prompt", "character_key" (one of "fox_cub","little_bear","wise_owl","sunny_bunny","star_buddy"), "emotion" ("happy","curious","surprised","determined","caring"), "bg_setting" ("sunny_meadow","starry_night","cozy_cottage","magic_woods"), "caption_badge" (2-4 uppercase words).
6. "thumbnail_hook": 3-4 punchy uppercase words.
7. "youtube_title": high-CTR US kids story title under 72 chars (NO #Shorts).
""".strip()

    models_env = os.environ.get("GEMINI_MODELS", "").strip()
    models = [m.strip() for m in models_env.split(",") if m.strip()] if models_env else list(orch.DEFAULT_GEMINI_MODELS)
    for model_name in models:
        try:
            orch.log(f"Generating 14-chapter long story with {model_name}...")
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(temperature=0.75, response_mime_type="application/json"),
            )
            raw = extract_json_payload(resp.text or "")
            scenes = raw.get("scenes") or []
            if len(scenes) >= 10:
                raw["sr_no"] = spec["id"]
                raw["series"] = spec["series"]
                raw.setdefault("title", spec["title"])
                raw.setdefault("moral", spec["moral"])
                raw.setdefault("theme_palette", spec["palette"])
                raw.setdefault("thumbnail_hook", spec["hook"])
                return raw
        except Exception as exc:
            orch.log(f"Long story Gemini {model_name} failed ({exc}); trying next.")
    return build_fallback_long_story(spec)


def main() -> int:
    parser = argparse.ArgumentParser(description="WonderTale Kids 16:9 Long-Form Story Pipeline")
    parser.add_argument("--saga-id", default="", help="Optional curated story ID")
    parser.add_argument("--dry-run", action="store_true", help="Render without YouTube upload")
    parser.add_argument("--privacy-status", default=os.environ.get("PRIVACY_STATUS", "public"))
    args = parser.parse_args()

    dry_run = bool(args.dry_run or orch.is_truthy(os.environ.get("DRY_RUN", "false")))
    pub_record = load_published_long()
    spec = pick_next_long_story(pub_record, args.saga_id or os.environ.get("SAGA_ID", "").strip())

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    story = generate_long_story_with_gemini(spec)
    LONG_SCRIPT_PATH.write_text(json.dumps(story, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # 1. Synthesize US English narration + gentle music mix via voice.py
    orch.log("Synthesizing US English long-story narration via voice.py...")
    subprocess.run(
        [
            sys.executable,
            str(ROOT_DIR / "voice.py"),
            "--script",
            str(LONG_SCRIPT_PATH),
            "--fps",
            str(int(os.environ.get("RENDER_FPS", "24") or "24")),
        ],
        check=True,
    )

    # 2. Generate 16:9 widescreen storybook illustrations (1344x768)
    orch.log("Generating 16:9 widescreen 3D storybook illustrations...")
    subprocess.run(
        [
            sys.executable,
            str(ROOT_DIR / "scripts" / "generate_storybook_shots.py"),
            "--script",
            str(LONG_SCRIPT_PATH),
            "--manifest",
            str(LONG_MANIFEST_PATH),
            "--width",
            "1344",
            "--height",
            "768",
        ],
        check=True,
    )

    # 3. Render 1920x1080 16:9 MP4 + Thumbnail via render.mjs
    orch.log("Rendering 1920x1080 16:9 long_story.mp4 & long_thumbnail.jpg...")
    subprocess.run(
        [
            "node",
            str(ROOT_DIR / "render.mjs"),
            "--width",
            "1920",
            "--height",
            "1080",
            "--compositor",
            str(LONG_COMPOSITOR_PATH),
            "--script",
            str(LONG_SCRIPT_PATH),
            "--lines",
            str(LONG_LINES_PATH),
            "--audio",
            str(LONG_AUDIO_PATH),
            "--manifest",
            str(LONG_MANIFEST_PATH),
            "--out-video",
            str(LONG_VIDEO_PATH),
            "--out-thumb",
            str(LONG_THUMB_PATH),
        ],
        check=True,
    )

    if dry_run:
        orch.log("DRY_RUN=true: skipping YouTube upload and published_long.json update.")
        return 0

    # 4. Upload to YouTube (US channel targeting) + custom thumbnail
    yt_title = str(story.get("youtube_title") or story["title"])[:95]
    yt_desc = str(story.get("youtube_description") or f"{story['title']} — WonderTale Kids Moral Story")
    yt_tags = list(story.get("tags") or ["WonderTale Kids", "bedtime stories for kids", "kids moral stories"])
    made_for_kids = orch.is_truthy(os.environ.get("MADE_FOR_KIDS", "false"))

    youtube = orch.build_youtube_client()
    orch.verify_youtube_channel(youtube, os.environ.get("EXPECTED_CHANNEL_NAME", "WonderTale Kids"))
    from googleapiclient.http import MediaFileUpload

    body = {
        "snippet": {
            "title": yt_title,
            "description": yt_desc,
            "tags": yt_tags,
            "categoryId": "1",
            "defaultLanguage": "en",
            "defaultAudioLanguage": "en-US",
        },
        "status": {
            "privacyStatus": args.privacy_status,
            "selfDeclaredMadeForKids": made_for_kids,
        },
    }
    media = MediaFileUpload(str(LONG_VIDEO_PATH), chunksize=8 * 1024 * 1024, resumable=True, mimetype="video/mp4")
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        _, response = request.next_chunk()
    video_id = response["id"]
    orch.log(f"Uploaded Long Story to YouTube: https://www.youtube.com/watch?v={video_id}")

    if LONG_THUMB_PATH.is_file():
        thumb_media = MediaFileUpload(str(LONG_THUMB_PATH), mimetype="image/jpeg")
        youtube.thumbnails().set(videoId=video_id, media_body=thumb_media).execute()
        orch.log("Uploaded custom 16:9 thumbnail.")

    pub_record.setdefault("published_ids", []).append(spec["id"])
    pub_record.setdefault("uploads", []).append({
        "id": spec["id"],
        "title": yt_title,
        "video_id": video_id,
        "uploaded_at": datetime.now(timezone.utc).isoformat(),
    })
    save_published_long(pub_record)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
