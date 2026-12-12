#!/usr/bin/env python3
"""Generate per-shot 9:16 3D Pixar/Disney storybook illustrations via Pollinations.ai."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_SCRIPT_PATH = ROOT_DIR / "data" / "script.json"
DEFAULT_MANIFEST_PATH = ROOT_DIR / "data" / "assets_manifest.json"
DEFAULT_SHOTS_DIR = ROOT_DIR / "cache" / "episode_shots"

STYLE_PREFIX = (
    "3D Pixar Disney animated movie style, vibrant storybook illustration, "
    "cute expressive animal characters, warm magical cinematic lighting, "
    "rich detailed background, soft depth of field, vertical 9:16, "
    "ultra colorful, high detail, no text, no watermark, no borders"
)

CHARACTER_DESCRIPTIONS = {
    "fox_cub": "cute little orange fox cub with fluffy white-tipped tail and big expressive amber eyes",
    "little_bear": "adorable fluffy brown bear cub with soft rounded ears and warm friendly smile",
    "wise_owl": "charming round wise owl with fluffy cream-and-chestnut feathers and bright golden eyes",
    "sunny_bunny": "sweet fluffy cream-white bunny with tall soft ears and rosy cheeks",
    "star_buddy": "magical cute glowing golden star companion with big twinkling eyes and tiny adventure boots",
}

EMOTION_MOODS = {
    "happy": "joyful bright smile, warm uplifting atmosphere",
    "curious": "wide-eyed curious wonder, head tilted slightly",
    "surprised": "delighted wide-eyed amazement, glowing highlights",
    "determined": "brave hopeful expression, sparkling focused eyes",
    "caring": "tender gentle caring expression, cozy heartwarming glow",
}

ACTION_FRAMINGS = {
    "wave_hello": "greeting warmly mid-scene in an expansive environment",
    "peek_wonder": "leaning forward eagerly toward a glowing magical discovery",
    "hop_in": "leaping playfully mid-air across the scenic trail",
    "bounce_talk": "interacting face-to-face with lively expressive gestures",
    "celebrate": "cheering joyfully together amid swirling golden sparkles",
}

SCENE_STYLE_DIRECTIVE = "wide cinematic storybook scene, characters interacting, dynamic action, expressive poses"

SETTING_DESCRIPTIONS = {
    "sunny_meadow": "sun-drenched wildflower meadow with golden sunbeams and fluffy clouds",
    "starry_night": "enchanted starry hilltop forest under a glowing crescent moon with warm fireflies",
    "cozy_cottage": "warm fairy-tale woodland cottage porch with glowing amber lanterns",
    "magic_woods": "whimsical enchanted forest with glowing pastel mushrooms and soft fairy light rays",
}

MIN_JPEG_BYTES = 4096
DEFAULT_COOLDOWN_SEC = 47.0
MAX_COOLDOWN_SEC = 75.0
RATE_LIMIT_COOLDOWN_SEC = 47.0
DEFAULT_MAX_UNIQUE_AI_SHOTS = 4
SHOT_WIDTH = 768
SHOT_HEIGHT = 1344


def log(msg: str) -> None:
    print(f"[generate_storybook_shots] {msg}", flush=True)


def clean_fragment(text: str, max_len: int = 160) -> str:
    """Normalize text into clean ASCII phrases safe for prompt URLs."""
    cleaned = re.sub(r"[^A-Za-z0-9\s,.'-]", " ", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,.-")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rsplit(" ", 1)[0].strip(" ,.-")
    return cleaned


def build_shot_prompt(script_data: dict[str, Any], shot: dict[str, Any], idx: int) -> str:
    """Build a vivid 9:16 3D Pixar/Disney storybook prompt for a specific shot."""
    visual_prompt = clean_fragment(
        shot.get("visual_prompt") or shot.get("scene_description") or shot.get("scene") or "",
        220,
    )
    char_key = str(shot.get("character_key") or "").strip().lower()
    char_desc = CHARACTER_DESCRIPTIONS.get(
        char_key,
        clean_fragment(char_key.replace("_", " "), 40) or "cute adorable animal friend",
    )
    emotion = str(shot.get("emotion") or "happy").strip().lower()
    mood_desc = EMOTION_MOODS.get(emotion, EMOTION_MOODS["happy"])
    action = str(shot.get("action_preset") or "bounce_talk").strip().lower()
    framing_desc = ACTION_FRAMINGS.get(action, ACTION_FRAMINGS["bounce_talk"])

    bg_key = str(shot.get("bg_setting") or script_data.get("theme_palette") or "sunny_meadow").strip().lower()
    setting_desc = SETTING_DESCRIPTIONS.get(bg_key, clean_fragment(bg_key.replace("_", " "), 60))

    narration_text = clean_fragment(shot.get("narration") or shot.get("text") or "", 120)

    if visual_prompt:
        parts = [STYLE_PREFIX, SCENE_STYLE_DIRECTIVE, visual_prompt]
        if emotion and emotion not in visual_prompt.lower():
            parts.append(mood_desc)
        if narration_text and len(visual_prompt) < 100:
            parts.append(narration_text)
    else:
        camera_angles = (
            "wide cinematic establishing shot",
            "dynamic environmental action shot",
            "wide storybook two-shot composition",
            "low-angle sweeping adventure view",
            "over-the-shoulder interaction shot",
            "side-tracking storytelling scene",
            "sweeping wide scenic panorama",
            "magical wide celebration composition",
        )
        angle_hint = camera_angles[idx % len(camera_angles)]
        parts = [
            STYLE_PREFIX,
            SCENE_STYLE_DIRECTIVE,
            f"{angle_hint}, {char_desc}",
            narration_text,
            setting_desc,
            framing_desc,
            mood_desc,
        ]

    prompt = ", ".join(p for p in parts if p)
    if len(prompt) > 650:
        prompt = prompt[:650].rsplit(",", 1)[0].strip(" ,")
    return prompt


def detect_image_format(data: bytes) -> str | None:
    """Identify downloaded image magic bytes so HTML/JSON error pages are rejected."""
    if len(data) < MIN_JPEG_BYTES:
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def validate_jpeg_file(path: Path) -> None:
    """Verify file exists, is non-empty, has JPEG headers, and decodes cleanly."""
    if not path.is_file():
        raise RuntimeError(f"Missing output JPEG: {path}")
    size = path.stat().st_size
    if size < MIN_JPEG_BYTES:
        raise RuntimeError(f"Output JPEG too small ({size} bytes): {path}")

    with open(path, "rb") as f:
        header = f.read(4)
    if not header.startswith(b"\xff\xd8\xff"):
        raise RuntimeError(f"Output file is not a valid JPEG (bad magic bytes): {path}")

    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_name,width,height",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode == 0:
            info = json.loads(proc.stdout or "{}")
            streams = info.get("streams") or []
            if not streams or int(streams[0].get("width", 0)) < 256:
                raise RuntimeError(f"Invalid decoded JPEG dimensions in {path}: {proc.stdout}")
    except FileNotFoundError:
        # ffprobe not strictly required if magic bytes & size passed
        pass


def save_as_jpeg(raw_bytes: bytes, fmt: str, out_path: Path) -> None:
    """Persist downloaded image bytes as a validated JPEG file."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "jpg":
        out_path.write_bytes(raw_bytes)
        validate_jpeg_file(out_path)
        return

    with tempfile.NamedTemporaryFile(suffix=f".{fmt}", delete=False) as tmp:
        tmp.write(raw_bytes)
        tmp_path = Path(tmp.name)

    try:
        proc = subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(tmp_path), "-frames:v", "1", "-q:v", "2", str(out_path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0 or not out_path.is_file():
            raise RuntimeError(f"ffmpeg JPEG conversion failed: {proc.stderr.strip()}")
        validate_jpeg_file(out_path)
    finally:
        tmp_path.unlink(missing_ok=True)


def render_fallback_storybook_jpeg(out_path: Path, shot_idx: int, palette: str) -> None:
    """Generate a warm colorful 9:16 storybook gradient JPEG for offline-smoke runs."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    palette_colors = {
        "sunny_meadow": (255, 200, 95),
        "starry_night": (65, 95, 210),
        "cozy_cottage": (245, 145, 95),
        "magic_woods": (75, 195, 165),
    }
    r, g, b = palette_colors.get(palette, (245, 185, 95))
    shift = (shot_idx * 17) % 45
    cx = 420 + (shot_idx % 3) * 120
    cy = 620 + (shot_idx % 2) * 160

    expr_r = f"clip({max(20, r//4)}+{min(200, r - r//4)}*exp(-((X-{cx})*(X-{cx})+(Y-{cy})*(Y-{cy}))/260000),0,255)"
    expr_g = f"clip({max(20, (g+shift)//4)}+{min(200, g - g//4)}*exp(-((X-{cx})*(X-{cx})+(Y-{cy})*(Y-{cy}))/260000),0,255)"
    expr_b = f"clip({max(30, b//3)}+{min(190, b - b//3)}*exp(-((X-{cx})*(X-{cx})+(Y-{cy})*(Y-{cy}))/260000),0,255)"

    proc = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"nullsrc=s=1080x1920:d=0.04,geq=r='{expr_r}':g='{expr_g}':b='{expr_b}'",
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Offline fallback JPEG generation failed for shot {shot_idx}: {proc.stderr.strip()}")
    validate_jpeg_file(out_path)


def _parse_retry_after(err: urllib.error.HTTPError, body: str, default_wait: float) -> float:
    """Extract wait seconds from Retry-After header or Pollinations error payload."""
    try:
        ra = err.headers.get("Retry-After") if err.headers else None
        if ra:
            return max(3.0, min(90.0, float(ra)))
    except ValueError:
        pass
    m = re.search(r"Retry after\s+(\d+(?:\.\d+)?)\s*s", body or "", flags=re.IGNORECASE)
    if m:
        return max(3.0, min(90.0, float(m.group(1))))
    return default_wait


def _wait_cooldown(rate_state: dict[str, float], has_api_key: bool) -> None:
    """Wait politely before next Pollinations HTTP call."""
    if has_api_key:
        return
    now = time.monotonic()
    next_ts = rate_state.get("next_ts", 0.0)
    if next_ts > now:
        wait_s = next_ts - now
        log(f"Polite cooldown: waiting {wait_s:.1f}s before next Pollinations request...")
        time.sleep(wait_s)


def fetch_pollinations_shot(
    prompt: str,
    seed: int,
    out_path: Path,
    rate_state: dict[str, float],
    timeout_sec: int = 90,
) -> str:
    """Fetch a 768x1344 9:16 3D storybook JPEG from Pollinations.ai (flux -> turbo fallback)."""
    encoded = urllib.parse.quote(prompt, safe="")
    models_and_retries = [
        ("flux", 3, timeout_sec),
        ("turbo", 3, max(45, timeout_sec - 25)),
    ]
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) WonderTaleKids/2.0",
        "Accept": "image/jpeg,image/png,image/webp,image/*,*/*;q=0.8",
    }
    api_key = os.environ.get("POLLINATIONS_API_KEY", "").strip()
    has_api_key = bool(api_key)
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    last_err: Exception | None = None
    for model, attempts, t_out in models_and_retries:
        for attempt in range(1, attempts + 1):
            _wait_cooldown(rate_state, has_api_key)
            url = (
                f"https://image.pollinations.ai/prompt/{encoded}"
                f"?width={SHOT_WIDTH}&height={SHOT_HEIGHT}&model={model}&nologo=true&seed={seed}"
            )
            req = urllib.request.Request(url, headers=headers)
            rate_state["next_ts"] = time.monotonic() + rate_state["cooldown"]
            try:
                with urllib.request.urlopen(req, timeout=t_out) as resp:
                    status = getattr(resp, "status", 200)
                    data = resp.read()
                if status != 200:
                    raise RuntimeError(f"HTTP {status}")
                fmt = detect_image_format(data)
                if not fmt:
                    raise RuntimeError(f"Non-image or tiny response ({len(data)} bytes)")
                save_as_jpeg(data, fmt, out_path)
                rate_state["next_ts"] = time.monotonic() + rate_state["cooldown"]
                return model
            except urllib.error.HTTPError as exc:
                last_err = exc
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", "replace")
                except Exception:
                    pass
                if exc.code in (429, 402):
                    has_retry_hint = bool(
                        (exc.headers and exc.headers.get("Retry-After"))
                        or re.search(r"Retry after\s+\d+", err_body, flags=re.IGNORECASE)
                    )
                    if exc.code == 402 and not has_retry_hint:
                        if attempt >= 2:
                            log(
                                f"HTTP 402 hard limit on {out_path.name} ({model}); "
                                "stopping further retries for this model."
                            )
                            break
                        wait_s = 5.0
                        rate_state["next_ts"] = time.monotonic() + wait_s
                        log(
                            f"HTTP 402 without Retry-After on {out_path.name} ({model}, attempt {attempt}/{attempts}); "
                            "trying fallback quickly in 5s..."
                        )
                        continue
                    wait_s = _parse_retry_after(exc, err_body, max(RATE_LIMIT_COOLDOWN_SEC, 25.0 * attempt)) + 3.0
                    rate_state["cooldown"] = min(MAX_COOLDOWN_SEC, max(rate_state["cooldown"], wait_s))
                    rate_state["next_ts"] = time.monotonic() + wait_s
                    log(
                        f"HTTP {exc.code} rate limit on {out_path.name} ({model}, attempt {attempt}/{attempts}); "
                        f"cooling down {wait_s:.0f}s..."
                    )
                elif exc.code in (500, 502, 503, 504):
                    wait_s = _parse_retry_after(exc, err_body, min(MAX_COOLDOWN_SEC, 18.0 * attempt))
                    rate_state["next_ts"] = time.monotonic() + wait_s
                    log(
                        f"HTTP {exc.code} server busy on {out_path.name} ({model}, attempt {attempt}/{attempts}); "
                        f"waiting {wait_s:.0f}s before retry..."
                    )
                else:
                    wait_s = 5.0 * attempt
                    rate_state["next_ts"] = time.monotonic() + wait_s
                    log(f"WARN {out_path.name} ({model}, attempt {attempt}/{attempts}): HTTP {exc.code}")
                if has_api_key:
                    time.sleep(min(wait_s, 15.0))
            except (urllib.error.URLError, TimeoutError, RuntimeError, OSError) as exc:
                last_err = exc
                wait_s = min(30.0, 6.0 * attempt)
                rate_state["next_ts"] = time.monotonic() + wait_s
                log(f"WARN {out_path.name} ({model}, attempt {attempt}/{attempts}): {exc}")
                if has_api_key:
                    time.sleep(min(wait_s, 10.0))

    raise RuntimeError(f"All Pollinations flux & turbo attempts failed for {out_path.name}: {last_err}")


def _resolve_max_unique_shots(total_shots: int) -> int:
    raw = os.environ.get("MAX_UNIQUE_AI_SHOTS", str(DEFAULT_MAX_UNIQUE_AI_SHOTS)).strip()
    try:
        parsed = int(raw) if raw else DEFAULT_MAX_UNIQUE_AI_SHOTS
    except ValueError:
        parsed = DEFAULT_MAX_UNIQUE_AI_SHOTS
    return max(1, min(total_shots, parsed))


def _pick_closest_saved_shot(
    saved_shots: list[dict[str, Any]],
    target_idx: int,
    cycle_mode: bool = False,
) -> dict[str, Any]:
    """Select an already-saved shot to reuse (cycling cleanly or closest index)."""
    if cycle_mode:
        return saved_shots[target_idx % len(saved_shots)]
    return min(saved_shots, key=lambda item: (abs(int(item["shot_index"]) - target_idx), int(item["shot_index"])))


def generate_storybook_shots(
    script_path: Path = DEFAULT_SCRIPT_PATH,
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
    shots_dir: Path = DEFAULT_SHOTS_DIR,
    allow_fallback: bool = False,
) -> dict[str, Any]:
    """Generate shot_0.jpg..shot_{N-1}.jpg (capping unique API calls) and write data/assets_manifest.json."""
    if not script_path.is_file():
        raise FileNotFoundError(f"Missing script.json at {script_path}")

    script_data = json.loads(script_path.read_text(encoding="utf-8"))
    raw_scenes = script_data.get("scenes") or script_data.get("shots") or []
    if not raw_scenes and isinstance(script_data.get("lines"), list):
        raw_scenes = [
            {"sceneIndex": i, "narration": ln if isinstance(ln, str) else ln.get("narration", ln.get("text", ""))}
            for i, ln in enumerate(script_data["lines"])
        ]
    if not raw_scenes:
        raise ValueError(f"{script_path} contains no scenes or shots.")

    shots_dir.mkdir(parents=True, exist_ok=True)
    for stale in shots_dir.glob("shot_*.jpg"):
        stale.unlink(missing_ok=True)

    title = str(script_data.get("title") or "WonderTale Kids Story").strip()
    series = str(script_data.get("series") or "WonderTale Classics").strip()
    palette = str(script_data.get("theme_palette") or "sunny_meadow").strip()

    seed_src = f"{script_data.get('sr_no', '')}|{series}|{title}"
    seed_base = int(hashlib.sha256(seed_src.encode("utf-8")).hexdigest()[:8], 16) % 1_000_000

    env_cooldown = os.environ.get("POLLINATIONS_COOLDOWN_SEC", "").strip()
    base_cooldown = float(env_cooldown) if env_cooldown else DEFAULT_COOLDOWN_SEC
    rate_state = {"next_ts": 0.0, "cooldown": max(0.0, base_cooldown)}

    max_unique_shots = _resolve_max_unique_shots(len(raw_scenes))
    log(
        f"Episode has {len(raw_scenes)} shots; capping unique Pollinations requests at "
        f"MAX_UNIQUE_AI_SHOTS={max_unique_shots} ({SHOT_WIDTH}x{SHOT_HEIGHT})."
    )

    shot_scenes: list[dict[str, Any]] = []
    saved_unique_shots: list[dict[str, Any]] = []
    char_shot_paths: dict[str, list[str]] = {}
    pollinations_quota_hit = False

    for idx, shot in enumerate(raw_scenes):
        prompt = build_shot_prompt(script_data, shot, idx)
        seed = seed_base + idx * 137 + 17
        out_path = shots_dir / f"shot_{idx}.jpg"
        char_key = str(shot.get("character_key") or "fox_cub").strip()
        bg_setting = str(shot.get("bg_setting") or palette).strip()

        if idx >= max_unique_shots and saved_unique_shots:
            donor = _pick_closest_saved_shot(saved_unique_shots, idx, cycle_mode=True)
            donor_path = Path(donor["image_path"])
            shutil.copyfile(donor_path, out_path)
            model_used = f"cycled:{donor_path.name}"
            log(f"Shot {idx + 1}/{len(raw_scenes)}: reusing {donor_path.name} -> {out_path.name} (cap={max_unique_shots})")
        elif pollinations_quota_hit and saved_unique_shots:
            donor = _pick_closest_saved_shot(saved_unique_shots, idx, cycle_mode=True)
            donor_path = Path(donor["image_path"])
            shutil.copyfile(donor_path, out_path)
            model_used = f"reused-402:{donor_path.name}"
            log(f"WARN Quota exhausted earlier; reusing {donor_path.name} -> {out_path.name}")
        else:
            log(f"Generating {out_path.name} ({idx + 1}/{len(raw_scenes)}, char={char_key}, setting={bg_setting})...")
            try:
                model_used = fetch_pollinations_shot(prompt, seed, out_path, rate_state)
            except Exception as exc:
                if "402" in str(exc):
                    pollinations_quota_hit = True
                if saved_unique_shots:
                    donor = _pick_closest_saved_shot(saved_unique_shots, idx, cycle_mode=True)
                    donor_path = Path(donor["image_path"])
                    shutil.copyfile(donor_path, out_path)
                    model_used = f"fallback-reuse:{donor_path.name}"
                    log(
                        f"WARN Pollinations failed on {out_path.name} ({exc}); "
                        f"gracefully reusing saved episode shot {donor_path.name} -> {out_path.name}."
                    )
                elif allow_fallback:
                    log(f"WARN Pollinations unavailable ({exc}); generating offline fallback for {out_path.name}")
                    render_fallback_storybook_jpeg(out_path, idx, bg_setting)
                    model_used = "offline-fallback"
                else:
                    raise

        validate_jpeg_file(out_path)
        abs_path = str(out_path.resolve())
        log(f"Saved {out_path.name} ({out_path.stat().st_size} bytes, model={model_used})")

        entry = {
            "shot_index": idx,
            "sceneIndex": int(shot.get("sceneIndex", idx)),
            "character_key": char_key,
            "emotion": str(shot.get("emotion") or "happy"),
            "action_preset": str(shot.get("action_preset") or "bounce_talk"),
            "bg_setting": bg_setting,
            "prompt": prompt,
            "model": model_used,
            "image_path": abs_path,
        }
        shot_scenes.append(entry)
        if not str(model_used).startswith(("cycled:", "reused-402:", "fallback-reuse:")):
            saved_unique_shots.append(entry)
        char_shot_paths.setdefault(char_key, []).append(abs_path)

    all_shot_paths = [s["image_path"] for s in shot_scenes]
    characters: dict[str, Any] = {}
    for c_key, paths in char_shot_paths.items():
        characters[c_key] = {
            "character_key": c_key,
            "source_layer": "pollinations_storybook_shots",
            "primary_path": paths[0],
            "variant_paths": paths,
        }

    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "title": title,
        "series": series,
        "theme_palette": palette,
        "cover_path": all_shot_paths[0],
        "cover_source": "pollinations_shot_0",
        "characters": characters,
        "shot_scenes": shot_scenes,
    }

    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log(f"Updated {manifest_path} with {len(shot_scenes)} 3D storybook shots.")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate per-shot 9:16 3D Pixar/Disney storybook art via Pollinations.ai")
    parser.add_argument("--script", default=str(DEFAULT_SCRIPT_PATH), help="Path to data/script.json")
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST_PATH), help="Path to data/assets_manifest.json")
    parser.add_argument("--out-dir", default=str(DEFAULT_SHOTS_DIR), help="Output directory for shot_*.jpg")
    parser.add_argument(
        "--allow-fallback",
        action="store_true",
        help="Allow offline procedural JPEG fallback if Pollinations.ai cannot be reached",
    )
    args = parser.parse_args()

    generate_storybook_shots(
        script_path=Path(args.script),
        manifest_path=Path(args.manifest),
        shots_dir=Path(args.out_dir),
        allow_fallback=bool(args.allow_fallback),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
