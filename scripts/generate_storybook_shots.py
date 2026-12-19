#!/usr/bin/env python3
"""Generate per-shot 9:16 3D Pixar/Disney storybook illustrations via Pollinations.ai."""

from __future__ import annotations

import argparse
import base64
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
    "3D Pixar Disney animated movie style, vibrant colorful storybook illustration, "
    "adorable expressive animal characters, warm magical cinematic lighting, "
    "rich detailed background, soft depth of field, clean full-bleed frame"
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
DEFAULT_MAX_UNIQUE_AI_SHOTS = 16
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


def build_shot_prompt(
    script_data: dict[str, Any],
    shot: dict[str, Any],
    idx: int,
    width: int = SHOT_WIDTH,
    height: int = SHOT_HEIGHT,
) -> str:
    """Build a vivid 9:16 or 16:9 3D Pixar/Disney storybook prompt for a specific shot."""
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
    aspect_phrase = "widescreen 16:9 cinematic scene" if width > height else "vertical 9:16 storybook scene"

    if visual_prompt:
        parts = [STYLE_PREFIX, aspect_phrase, visual_prompt, setting_desc]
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
            aspect_phrase,
            f"{angle_hint}, {char_desc}",
            narration_text,
            setting_desc,
            framing_desc,
            mood_desc,
        ]

    prompt = ", ".join(p for p in parts if p)
    if len(prompt) > 520:
        prompt = prompt[:520].rsplit(",", 1)[0].strip(" ,")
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


def save_as_jpeg(
    raw_bytes: bytes,
    fmt: str,
    out_path: Path,
    width: int = SHOT_WIDTH,
    height: int = SHOT_HEIGHT,
    crop_bottom_ratio: float = 0.0,
) -> None:
    """Persist downloaded image bytes normalized to exact target JPEG dimensions."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "jpg" and crop_bottom_ratio <= 0:
        out_path.write_bytes(raw_bytes)
        validate_jpeg_file(out_path)
        return

    with tempfile.NamedTemporaryFile(suffix=f".{fmt}", delete=False) as tmp:
        tmp.write(raw_bytes)
        tmp_path = Path(tmp.name)

    try:
        crop_prefix = f"crop=iw:trunc(ih*{1.0 - crop_bottom_ratio:.4f}/2)*2:0:0," if crop_bottom_ratio > 0 else ""
        vf = f"{crop_prefix}scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}"
        proc = subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(tmp_path), "-vf", vf, "-frames:v", "1", "-q:v", "2", str(out_path)],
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


def _wait_cooldown(rate_state: dict[str, float], skip_cooldown: bool) -> None:
    """Wait politely before next Pollinations HTTP call."""
    if skip_cooldown:
        return
    now = time.monotonic()
    next_ts = rate_state.get("next_ts", 0.0)
    if next_ts > now:
        wait_s = next_ts - now
        log(f"Polite cooldown: waiting {wait_s:.1f}s before next Pollinations request...")
        time.sleep(wait_s)


def fetch_cloudflare_shot(
    prompt: str,
    seed: int,
    out_path: Path,
    account_id: str,
    api_token: str,
    email: str = "",
    width: int = SHOT_WIDTH,
    height: int = SHOT_HEIGHT,
    timeout_sec: int = 75,
) -> str:
    """Generate an illustration via Cloudflare Workers AI (10,000 free neurons/day, auto-resets daily)."""
    cf_w, cf_h = (1344, 768) if width > height else (768, 1344)
    models = [
        ("@cf/leonardo/lucid-origin", {"prompt": prompt, "width": cf_w, "height": cf_h, "seed": seed % 2_147_483_647}),
        ("@cf/black-forest-labs/flux-1-schnell", {"prompt": prompt, "steps": 6}),
    ]
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "WonderTaleKids/2.0",
    }
    if email:
        headers["X-Auth-Email"] = email
        headers["X-Auth-Key"] = api_token
    else:
        headers["Authorization"] = f"Bearer {api_token}"

    last_err: Exception | None = None
    for model_id, payload in models:
        url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model_id}"
        body_bytes = json.dumps(payload).encode("utf-8")
        for attempt in range(1, 3):
            try:
                req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                    raw = resp.read()
                img_bytes = None
                fmt = detect_image_format(raw)
                if fmt:
                    img_bytes = raw
                else:
                    parsed = json.loads(raw.decode("utf-8", "replace"))
                    b64 = ((parsed.get("result") or {}).get("image")) if isinstance(parsed, dict) else None
                    if not b64:
                        raise RuntimeError(f"Unexpected Cloudflare response: {str(parsed)[:200]}")
                    img_bytes = base64.b64decode(b64)
                    fmt = detect_image_format(img_bytes) or "png"
                save_as_jpeg(img_bytes, fmt, out_path, width=width, height=height)
                return f"cloudflare:{model_id.split('/')[-1]}"
            except urllib.error.HTTPError as exc:
                last_err = exc
                err_txt = ""
                try:
                    err_txt = exc.read().decode("utf-8", "replace")[:250]
                except Exception:
                    pass
                log(f"WARN Cloudflare {model_id} ({out_path.name}, attempt {attempt}): HTTP {exc.code} {err_txt}")
                if exc.code in (401, 403, 404) or (exc.code == 429 and ("neurons" in err_txt.lower() or "4006" in err_txt)):
                    break
                time.sleep(3.0 * attempt)
            except Exception as exc:
                last_err = exc
                log(f"WARN Cloudflare {model_id} ({out_path.name}, attempt {attempt}): {exc}")
                time.sleep(3.0 * attempt)
    raise RuntimeError(f"All Cloudflare Workers AI attempts failed for {out_path.name}: {last_err}")


def fetch_pollinations_shot(
    prompt: str,
    seed: int,
    out_path: Path,
    rate_state: dict[str, Any],
    timeout_sec: int = 90,
    *,
    width: int = SHOT_WIDTH,
    height: int = SHOT_HEIGHT,
    allow_gen: bool = True,
    allow_legacy: bool = True,
) -> str:
    """Fetch a 3D storybook JPEG from Pollinations (gen.pollinations.ai when funded, legacy sana fallback)."""
    encoded = urllib.parse.quote(prompt, safe="")
    api_key = os.environ.get("POLLINATIONS_API_KEY", "").strip()
    has_api_key = bool(api_key)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) WonderTaleKids/2.0",
        "Accept": "image/jpeg,image/png,image/webp,image/*,*/*;q=0.8",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    attempts_plan = []
    if allow_gen and has_api_key and not rate_state.get("skip_gen_pollinations"):
        attempts_plan.extend([
            ("https://gen.pollinations.ai/image/{encoded}?width={w}&height={h}&model={m}&nologo=true&seed={s}", "zimage", 2, timeout_sec, width, height, True),
            ("https://gen.pollinations.ai/image/{encoded}?width={w}&height={h}&model={m}&nologo=true&seed={s}", "flux-2-flex", 2, timeout_sec, width, height, True),
            ("https://gen.pollinations.ai/image/{encoded}?width={w}&height={h}&model={m}&nologo=true&seed={s}", "black-forest-labs/flux.1.1-pro", 2, timeout_sec, width, height, True),
            ("https://gen.pollinations.ai/image/{encoded}?width={w}&height={h}&model={m}&nologo=true&seed={s}", "flux", 2, timeout_sec, width, height, True),
        ])
    if allow_legacy:
        attempts_plan.extend([
            ("https://image.pollinations.ai/prompt/{encoded}?width={w}&height={h}&model={m}&nologo=true&seed={s}", "sana", 4, max(60, timeout_sec), width, height, False),
        ])

    last_err: Exception | None = None
    for url_tpl, model, attempts, t_out, req_w, req_h, is_gen_endpoint in attempts_plan:
        if is_gen_endpoint and rate_state.get("skip_gen_pollinations"):
            continue
        for attempt in range(1, attempts + 1):
            skip_cd = bool(has_api_key and is_gen_endpoint)
            _wait_cooldown(rate_state, skip_cd)
            url = url_tpl.format(encoded=encoded, w=req_w, h=req_h, m=urllib.parse.quote(model, safe=""), s=seed)
            req_headers = dict(headers)
            if not is_gen_endpoint and rate_state.get("skip_sana_auth"):
                req_headers.pop("Authorization", None)
            req = urllib.request.Request(url, headers=req_headers)
            cooldown = 3.0 if skip_cd else float(rate_state.get("cooldown", DEFAULT_COOLDOWN_SEC))
            rate_state["next_ts"] = time.monotonic() + cooldown
            try:
                with urllib.request.urlopen(req, timeout=t_out) as resp:
                    status = getattr(resp, "status", 200)
                    data = resp.read()
                if status != 200:
                    raise RuntimeError(f"HTTP {status}")
                fmt = detect_image_format(data)
                if not fmt:
                    raise RuntimeError(f"Non-image or tiny response ({len(data)} bytes)")
                crop_bottom = 0.06 if not is_gen_endpoint else 0.0
                save_as_jpeg(data, fmt, out_path, width=width, height=height, crop_bottom_ratio=crop_bottom)
                rate_state["next_ts"] = time.monotonic() + cooldown
                return f"pollinations:{model}"
            except urllib.error.HTTPError as exc:
                last_err = exc
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", "replace")[:300]
                except Exception:
                    pass
                if exc.code == 402 and is_gen_endpoint and "INSUFFICIENT_BALANCE" in err_body.upper():
                    log("gen.pollinations.ai balance is empty (402); skipping to next image backend.")
                    rate_state["skip_gen_pollinations"] = True
                    break
                if exc.code in (429, 402):
                    wait_s = _parse_retry_after(exc, err_body, max(RATE_LIMIT_COOLDOWN_SEC, 25.0 * attempt)) + 3.0
                    rate_state["cooldown"] = min(MAX_COOLDOWN_SEC, max(float(rate_state.get("cooldown", DEFAULT_COOLDOWN_SEC)), wait_s))
                    rate_state["next_ts"] = time.monotonic() + wait_s
                    if not is_gen_endpoint and has_api_key and "INSUFFICIENT_BALANCE" in err_body.upper():
                        rate_state["skip_sana_auth"] = True
                    log(
                        f"HTTP {exc.code} rate limit on {out_path.name} ({model}, attempt {attempt}/{attempts}); "
                        f"cooling down {wait_s:.0f}s..."
                    )
                    if attempt < attempts:
                        sleep_s = min(wait_s, 15.0) if is_gen_endpoint else wait_s
                        time.sleep(sleep_s)
                elif exc.code in (500, 502, 503, 504):
                    wait_s = _parse_retry_after(exc, err_body, min(MAX_COOLDOWN_SEC, 18.0 * attempt))
                    rate_state["next_ts"] = time.monotonic() + wait_s
                    log(
                        f"HTTP {exc.code} server busy on {out_path.name} ({model}, attempt {attempt}/{attempts}); "
                        f"waiting {wait_s:.0f}s before retry..."
                    )
                    if attempt < attempts:
                        time.sleep(min(20.0, 5.0 * attempt))
                else:
                    wait_s = 5.0 * attempt
                    rate_state["next_ts"] = time.monotonic() + wait_s
                    log(f"WARN {out_path.name} ({model}, attempt {attempt}/{attempts}): HTTP {exc.code}")
                    if attempt < attempts:
                        time.sleep(min(15.0, wait_s))
            except (urllib.error.URLError, TimeoutError, RuntimeError, OSError) as exc:
                last_err = exc
                wait_s = min(30.0, 6.0 * attempt)
                rate_state["next_ts"] = time.monotonic() + wait_s
                log(f"WARN {out_path.name} ({model}, attempt {attempt}/{attempts}): {exc}")
                if attempt < attempts:
                    time.sleep(min(15.0, wait_s))

    raise RuntimeError(f"All Pollinations attempts failed for {out_path.name}: {last_err}")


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
    width: int = SHOT_WIDTH,
    height: int = SHOT_HEIGHT,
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
        f"Episode has {len(raw_scenes)} shots; capping unique requests at "
        f"MAX_UNIQUE_AI_SHOTS={max_unique_shots} ({width}x{height})."
    )

    shot_scenes: list[dict[str, Any]] = []
    saved_unique_shots: list[dict[str, Any]] = []
    char_shot_paths: dict[str, list[str]] = {}
    pollinations_quota_hit = False

    for idx, shot in enumerate(raw_scenes):
        prompt = build_shot_prompt(script_data, shot, idx, width=width, height=height)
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
            model_used = None
            cf_account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
            cf_token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
            cf_email = os.environ.get("CLOUDFLARE_EMAIL", "").strip()
            has_pollinations_key = bool(os.environ.get("POLLINATIONS_API_KEY", "").strip())

            # 1) Try gen.pollinations.ai (zimage / flux-2-flex / flux.1.1-pro) if funded
            if has_pollinations_key and not rate_state.get("skip_gen_pollinations"):
                try:
                    model_used = fetch_pollinations_shot(
                        prompt,
                        seed,
                        out_path,
                        rate_state,
                        width=width,
                        height=height,
                        allow_gen=True,
                        allow_legacy=False,
                    )
                except Exception as exc:
                    log(f"WARN gen.pollinations.ai skipped for {out_path.name} ({exc}).")

            # 2) Permanent daily-free Cloudflare Workers AI (lucid-origin -> flux-1-schnell)
            if model_used is None and cf_account and cf_token and not rate_state.get("skip_cloudflare"):
                try:
                    model_used = fetch_cloudflare_shot(
                        prompt,
                        seed,
                        out_path,
                        account_id=cf_account,
                        api_token=cf_token,
                        email=cf_email,
                        width=width,
                        height=height,
                    )
                except Exception as exc:
                    log(f"WARN Cloudflare failed for {out_path.name} ({exc}); falling back to legacy Pollinations.")
                    if any(tok in str(exc) for tok in ("401", "403", "429")):
                        rate_state["skip_cloudflare"] = True

            # 3) Legacy Pollinations sana fallback
            if model_used is None:
                try:
                    model_used = fetch_pollinations_shot(
                        prompt,
                        seed,
                        out_path,
                        rate_state,
                        width=width,
                        height=height,
                        allow_gen=False,
                        allow_legacy=True,
                    )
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
    parser.add_argument("--width", type=int, default=SHOT_WIDTH, help="Target shot width")
    parser.add_argument("--height", type=int, default=SHOT_HEIGHT, help="Target shot height")
    parser.add_argument(
        "--allow-fallback",
        action="store_true",
        help="Allow offline procedural JPEG fallback if remote backends cannot be reached",
    )
    args = parser.parse_args()

    generate_storybook_shots(
        script_path=Path(args.script),
        manifest_path=Path(args.manifest),
        shots_dir=Path(args.out_dir),
        allow_fallback=bool(args.allow_fallback),
        width=int(args.width),
        height=int(args.height),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
