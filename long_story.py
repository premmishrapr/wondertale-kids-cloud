#!/usr/bin/env python3
"""Zero Margin — 16:9 Extreme Survival Case Files Pipeline (2x/Week US Peak)."""

from __future__ import annotations

import argparse
import json
import os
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

CURATED_LONG_CASES = [
    {
        "id": "long_jacobs_well_chamber_4",
        "series": "Cave Diving Files",
        "title": "Why Divers Never Enter Jacob's Well Past 120 Feet",
        "angle": "Beneath an innocent Texas spring lies a narrow limestone chimney where silt-outs erase visibility in under two seconds.",
        "palette": "cave_diving",
        "hook": "NO EXIT BELOW",
    },
    {
        "id": "long_endurance_pack_ice_1915",
        "series": "Arctic Expeditions",
        "title": "The 1915 Ship Trapped in Antarctic Ice for 10 Months",
        "angle": "Twenty-eight men watched polar pack ice slowly crush their wooden ship hundreds of miles from the nearest outpost.",
        "palette": "arctic_ice",
        "hook": "CRUSHED BY ICE",
    },
    {
        "id": "long_north_sea_umbilical_loss",
        "series": "Deep Sea Disasters",
        "title": "How a Diver Survived 30 Minutes Without Air at 300 Feet",
        "angle": "A dynamic positioning failure snapped his lifeline in freezing pitch-black North Sea pressure with five minutes of bailout gas.",
        "palette": "deep_sea",
        "hook": "ZERO AIR AT 300 FT",
    },
    {
        "id": "long_everest_death_zone_storm",
        "series": "Mountain Survival",
        "title": "How One Mistake Stranded Climbers Above 26,000 Feet",
        "angle": "A sudden jet-stream whiteout locked the summit ridge in minus-40 winds while bottled oxygen dropped to critical levels.",
        "palette": "everest_ridge",
        "hook": "DEATH ZONE TRAP",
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


def pick_next_long_case(pub_record: dict[str, Any], forced_id: str = "") -> dict[str, Any]:
    done = set(pub_record.get("published_ids") or [])
    if forced_id:
        for item in CURATED_LONG_CASES:
            if item["id"] == forced_id:
                return item
    for item in CURATED_LONG_CASES:
        if item["id"] not in done:
            return item
    idx = len(pub_record.get("uploads") or []) % len(CURATED_LONG_CASES)
    base = dict(CURATED_LONG_CASES[idx])
    base["id"] = f"{base['id']}_ep{len(pub_record.get('uploads') or []) + 1}"
    return base


def build_fallback_long_case(spec: dict[str, Any]) -> dict[str, Any]:
    title = orch.apply_safety_filter(spec["title"])
    series = spec["series"]
    angle = orch.apply_safety_filter(spec["angle"])
    palette = spec["palette"]

    env_desc = {
        "cave_diving": "flooded limestone cave passage, narrow rock squeeze, suspended silt clouds, cold turquoise-black water",
        "arctic_ice": "crushing polar pack ice, frosted wooden ship timbers, howling blizzard fog, stark blue-grey twilight",
        "deep_sea": "crushing abyssal North Sea seabed, industrial saturation diving bell, severed umbilical cable, cold floodlights",
        "everest_ridge": "knife-edge Himalayan snow ridge at 28,000 feet, howling whiteout storm, iced oxygen masks, sheer cliff drop",
    }.get(palette, "extreme subterranean survival environment, harsh shadows, volumetric headlamp beam")

    style_tail = (
        "dark claustrophobic hyper-realistic cinematic survival documentary photography, "
        "volumetric headlamp and spotlight beams, moody atmospheric haze, dramatic camera angle, "
        "zero text, zero watermarks, 16:9 widescreen"
    )

    beats = [
        ("tense", "No signal. No backup line. One small miscalculation puts everything past the point of return.", f"Extreme close-up of a gloved hand gripping a tensioned guide line inside {env_desc}", "POINT OF NO RETURN", "BOOM!"),
        ("dread", f"That is the unforgiving reality behind {title.lower()}.", f"Wide dramatic establishing shot of {env_desc} under ominous storm or abyssal shadow", "CASE FILE OPEN", "WHOOSH!"),
        ("tense", angle, f"Tense medium shot of an expedition specialist checking pressure gauges and gear inside {env_desc}", "CRITICAL RISK", "PING!"),
        ("claustrophobic", "At first, conditions looked manageable—clear readings, steady breathing, and a routine plan.", f"Over-the-shoulder shot moving deeper into {env_desc} as a single narrow light beam cuts forward", "THE DESCENT", ""),
        ("urgent", "Then the environment shifted faster than anyone could correct.", f"Dynamic low-angle shot of sudden turbulence, swirling silt, snow, or shifting ice slamming across {env_desc}", "SYSTEM FAILURE", "SNAP!"),
        ("dread", "Every gauge began creeping toward its red line at once.", f"Macro documentary frame of a frosted analog pressure gauge trembling inside {env_desc}", "RED LINE", "HEARTBEAT!"),
        ("claustrophobic", "In conditions like this, panic burns precious reserve supply up to three times faster.", f"Tight claustrophobic frame facing a helmet visor glowing faintly in dark {env_desc}", "ZERO VISIBILITY", "THUD!"),
        ("tense", "Physics takes over where guesswork ends—pressure, cold, and time leave zero margin.", f"Dramatic wide cross-section style cinematic angle showing vast dark scale dwarfing one lone explorer in {env_desc}", "COLD PHYSICS", ""),
        ("urgent", "Rescue teams miles away raced against collapsing weather and failing equipment.", f"Gritty night documentary shot of emergency beacons and floodlights piercing harsh mist near {env_desc}", "RACE AGAINST TIME", "PING!"),
        ("tense", "The only way through was total discipline—slow breaths, strict landmarks, and trusting instruments over instinct.", f"Steady close-up of gloved fingers tracing a taut guideline knot illuminated by headlamp in {env_desc}", "STAY CALM", ""),
        ("urgent", "Minutes stretched into hours while the margin between rescue and disaster narrowed to inches.", f"High-tension silhouette shot framed inside a tight corridor of {env_desc} backlit by harsh light", "FINAL MARGIN", "HEARTBEAT!"),
        ("dread", "One final obstacle blocked the exit route just shy of safety.", f"Dramatic low-angle view staring upward toward a distant shaft of dim light through {env_desc}", "ONE LAST WALL", "THUD!"),
        ("relief", "Inch by inch, the narrow gap finally gave way to open air and waiting recovery lights.", f"Atmospheric wide cinematic shot of dim dawn rescue lights emerging beyond the edge of {env_desc}", "BREAKING THROUGH", "WHOOSH!"),
        ("tense", "Out here, survival rarely comes down to luck—it comes down to the one mistake you refuse to make.", f"Slow haunting wide pull-back shot of lone beacon light fading across vast silent {env_desc}", "ZERO MARGIN", "BOOM!"),
    ]

    scenes = []
    for idx, (emo, narr, vis, badge, sfx) in enumerate(beats):
        scenes.append({
            "sceneIndex": idx,
            "narration": orch.apply_safety_filter(narr),
            "visual_prompt": f"{vis}, {style_tail}",
            "character_key": "explorer",
            "emotion": emo,
            "action_preset": "push_in" if idx % 2 == 0 else "drift_right",
            "bg_setting": palette,
            "caption_badge": badge,
            "sfx_cue": sfx,
        })

    desc = orch.apply_safety_filter(
        f"{title}\n\n{angle}\n\n"
        "Zero Margin breaks down real extreme survival incidents, narrow escapes, and the unforgiving physics of the planet's harshest environments.\n\n"
        "#survival #truestory #cavediving #deepsea #documentary"
    )
    return {
        "sr_no": spec["id"],
        "series": series,
        "title": title,
        "theme_palette": palette,
        "thumbnail_hook": spec["hook"],
        "scenes": scenes,
        "youtube_title": title[:72],
        "youtube_description": desc,
        "tags": [
            "Zero Margin",
            "extreme survival",
            "true survival stories",
            "cave diving",
            "deep sea disaster",
            "mountain survival",
            "survival documentary",
            series,
        ],
    }


def generate_long_case_with_gemini(spec: dict[str, Any]) -> dict[str, Any]:
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        orch.log("No GEMINI_API_KEY set; using curated 14-chapter extreme survival case file.")
        return build_fallback_long_case(spec)

    try:
        from google import genai
        from google.genai import types
    except Exception:
        return build_fallback_long_case(spec)

    client = genai.Client(api_key=api_key)
    prompt = f"""
You are the lead documentary scriptwriter for "Zero Margin" — a serious, high-retention US adult YouTube channel covering Extreme Survival & Real Disasters.
Write a gripping, reach-safe 14-scene 16:9 Long-Form Case File (~2.5 to 3.5 minutes spoken).

Case Brief:
- Series: {spec['series']}
- Title: {spec['title']}
- Angle: {spec['angle']}
- Palette: {spec['palette']}

STRICT RULES:
1. Return ONLY valid JSON with keys: "title", "theme_palette", "thumbnail_hook", "scenes", "youtube_title", "youtube_description", "tags".
2. "scenes" MUST contain EXACTLY 14 distinct scene objects (sceneIndex 0..13).
3. Scene 0 MUST open mid-crisis with an immediate shock hook (NO "In this video", NO "Welcome", NO slow intro).
4. Each scene narration MUST be 20 to 30 spoken words — serious, gripping documentary pacing.
5. Do NOT include any outro, summary, or "subscribe/follow" CTA. Focus strictly on survival decisions, narrow escapes, physics of extreme environments, and critical mistakes.
6. SAFETY FILTER: NEVER use graphic suppressed words (suicide, corpse, mutilated, gore, died brutally, bloodbath, slaughter).
7. Each scene MUST have a unique widescreen 16:9 "visual_prompt" (22-35 words) describing dark, claustrophobic, hyper-realistic cinematic survival documentary photography with volumetric headlamp/spotlight beams, zero text, zero watermarks, zero cartoons.
8. Each scene keys: "sceneIndex", "narration", "visual_prompt", "emotion" ("tense","urgent","claustrophobic","dread","relief"), "bg_setting" ("cave_diving","everest_ridge","deep_sea","arctic_ice","desert_canyon","underground_mine"), "caption_badge" (2-3 uppercase words), "sfx_cue" ("BOOM!","THUD!","HEARTBEAT!","WHOOSH!","PING!","SNAP!", or "").
9. "thumbnail_hook": 2-4 punchy uppercase words.
10. "youtube_title": high-CTR US curiosity title under 72 chars (NO #Shorts).
""".strip()

    models_env = os.environ.get("GEMINI_MODELS", "").strip()
    models = [m.strip() for m in models_env.split(",") if m.strip()] if models_env else list(orch.DEFAULT_GEMINI_MODELS)
    for model_name in models:
        try:
            orch.log(f"Generating 14-scene survival case file with {model_name}...")
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(temperature=0.7, response_mime_type="application/json"),
            )
            raw = orch.extract_json_payload(resp.text or "")
            scenes = raw.get("scenes") or []
            if len(scenes) >= 10:
                raw["sr_no"] = spec["id"]
                raw["series"] = spec["series"]
                raw["title"] = orch.apply_safety_filter(str(raw.get("title") or spec["title"]))
                raw["youtube_title"] = orch.apply_safety_filter(str(raw.get("youtube_title") or raw["title"]))[:72]
                raw["youtube_description"] = orch.apply_safety_filter(
                    str(raw.get("youtube_description") or f"{raw['title']}\n\n#survival #truestory #cavediving #deepsea")
                )
                raw.setdefault("theme_palette", spec["palette"])
                raw.setdefault("thumbnail_hook", spec["hook"])
                for idx, sc in enumerate(scenes):
                    sc["sceneIndex"] = idx
                    sc["narration"] = orch.apply_safety_filter(str(sc.get("narration") or ""))
                    sc["visual_prompt"] = orch.apply_safety_filter(str(sc.get("visual_prompt") or ""))
                    sc["character_key"] = "explorer"
                    sc.setdefault("bg_setting", spec["palette"])
                    sc.setdefault("caption_badge", f"PART {idx + 1}")
                raw["scenes"] = scenes
                return raw
        except Exception as exc:
            orch.log(f"Long case Gemini {model_name} failed ({exc}); trying next.")
    return build_fallback_long_case(spec)


def main() -> int:
    parser = argparse.ArgumentParser(description="Zero Margin 16:9 Extreme Survival Case Files Pipeline")
    parser.add_argument("--saga-id", default="", help="Optional curated case ID")
    parser.add_argument("--dry-run", action="store_true", help="Render without YouTube upload")
    parser.add_argument("--privacy-status", default=os.environ.get("PRIVACY_STATUS", "public"))
    args = parser.parse_args()

    dry_run = bool(args.dry_run or orch.is_truthy(os.environ.get("DRY_RUN", "false")))
    pub_record = load_published_long()
    spec = pick_next_long_case(pub_record, args.saga_id or os.environ.get("SAGA_ID", "").strip())

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    story = generate_long_case_with_gemini(spec)
    LONG_SCRIPT_PATH.write_text(json.dumps(story, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # 1. Synthesize deep US male documentary narration (unclamped via --long)
    orch.log("Synthesizing US documentary long-form narration via voice.py (--long)...")
    env = os.environ.copy()
    env["LONG_MODE"] = "1"
    subprocess.run(
        [
            sys.executable,
            str(ROOT_DIR / "voice.py"),
            "--script",
            str(LONG_SCRIPT_PATH),
            "--fps",
            str(int(os.environ.get("RENDER_FPS", "24") or "24")),
            "--long",
        ],
        env=env,
        check=True,
    )

    # 2. Generate 16:9 dark cinematic survival documentary visuals (1344x768)
    orch.log("Generating 16:9 cinematic survival visuals...")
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

    # 4. Upload to YouTube (Not Made for Kids, Category 27 Education, en-US) + custom thumbnail
    yt_title = orch.apply_safety_filter(str(story.get("youtube_title") or story["title"]))[:95]
    yt_desc = orch.apply_safety_filter(
        str(story.get("youtube_description") or f"{story['title']} — Zero Margin Extreme Survival\n\n#survival #truestory #cavediving #deepsea")
    )
    yt_tags = [
        orch.apply_safety_filter(str(t))
        for t in (story.get("tags") or ["Zero Margin", "extreme survival", "true survival stories", "cave diving", "deep sea"])
        if str(t).strip()
    ]

    youtube = orch.build_youtube_client()
    orch.verify_youtube_channel(youtube, os.environ.get("EXPECTED_CHANNEL_NAME", orch.DEFAULT_CHANNEL_NAME))
    from googleapiclient.http import MediaFileUpload

    body = {
        "snippet": {
            "title": yt_title,
            "description": yt_desc,
            "tags": yt_tags,
            "categoryId": os.environ.get("YOUTUBE_CATEGORY_ID", orch.DEFAULT_CATEGORY_ID),
            "defaultLanguage": "en-US",
            "defaultAudioLanguage": "en-US",
        },
        "status": {
            "privacyStatus": args.privacy_status,
            "selfDeclaredMadeForKids": False,
        },
    }
    media = MediaFileUpload(str(LONG_VIDEO_PATH), chunksize=8 * 1024 * 1024, resumable=True, mimetype="video/mp4")
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        _, response = request.next_chunk()
    video_id = response["id"]
    orch.log(f"Uploaded Zero Margin Long Case to YouTube: https://www.youtube.com/watch?v={video_id}")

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
