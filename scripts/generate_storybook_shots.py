#!/usr/bin/env python3
"""Generate per-shot 9:16 / 16:9 hyper-realistic cinematic survival documentary frames for Zero Margin.

Image provider waterfall (strictly preserves existing secrets & auth):
  1. Pollinations gen.pollinations.ai locked to model=flux (POLLINATIONS_API_KEY)
  2. Hugging Face Inference API black-forest-labs/FLUX.1-schnell (HF_TOKEN)
  3. Cloudflare Workers AI @cf/leonardo/lucid-origin -> flux-1-schnell (CLOUDFLARE_*)
  4. Legacy Pollinations image.pollinations.ai model=flux (full cooldown + watermark trim)
"""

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
    "dark claustrophobic hyper-realistic cinematic survival documentary photography, "
    "volumetric headlamp and spotlight beams cutting through dense mist and particles, "
    "moody realistic atmosphere, dramatic camera angle, gritty film grain, sharp photorealistic textures, "
    "high contrast teal-slate and amber rim lighting, real-world documentary realism, clean full-bleed frame"
)

EMOTION_MOODS = {
    "tense": "high-stakes suspense, stark shadows, dramatic contrast",
    "urgent": "desperate survival urgency, harsh blinking amber warning glow",
    "claustrophobic": "tight oppressive rock walls closing in, suffocating darkness",
    "dread": "ominous abyssal silence, chilling cold blue-black shadow depth",
    "relief": "piercing warm rescue spotlight breaking through freezing mist",
}

SETTING_DESCRIPTIONS = {
    "cave_diving": "flooded narrow limestone underwater cave passage, murky swirling silt clouds, lone diver headlamp beam",
    "everest_ridge": "treacherous knife-edge Himalayan ice ridge above clouds, violent twilight spindrift blizzard, alpine gear",
    "deep_sea": "crushing pitch-black deep ocean floor, steel diving bell, amber floodlights, rising air bubbles",
    "arctic_ice": "jagged towering Antarctic pack ice crushing a dark wooden expedition ship hull under stormy grey skies",
    "desert_canyon": "deep narrow sandstone slot canyon fissure, stark vertical shaft of light, massive wedged boulder",
    "underground_mine": "collapsed subterranean rock shaft, timber beams, drifting dust clouds, single flickering helmet lamp",
}

MIN_JPEG_BYTES = 4096
DEFAULT_COOLDOWN_SEC = 47.0
MAX_COOLDOWN_SEC = 75.0
RATE_LIMIT_COOLDOWN_SEC = 47.0
DEFAULT_MAX_UNIQUE_AI_SHOTS = 10
SHOT_WIDTH = 768
SHOT_HEIGHT = 1344


def log(msg: str) -> None:
    print(f"[generate_shots] {msg}", flush=True)


def clean_fragment(text: str, max_len: int = 180) -> str:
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
    """Build a vivid 9:16 or 16:9 dark hyper-realistic survival documentary prompt."""
    visual_prompt = clean_fragment(
        shot.get("visual_prompt") or shot.get("scene_description") or shot.get("scene") or "",
        230,
    )
    emotion = str(shot.get("emotion") or "tense").strip().lower()
    mood_desc = EMOTION_MOODS.get(emotion, EMOTION_MOODS["tense"])
    bg_key = str(shot.get("bg_setting") or script_data.get("theme_palette") or "cave_diving").strip().lower()
    setting_desc = SETTING_DESCRIPTIONS.get(bg_key, clean_fragment(bg_key.replace("_", " "), 60))
    narration_text = clean_fragment(shot.get("narration") or shot.get("text") or "", 110)
    aspect_phrase = "widescreen 16:9 cinematic documentary shot" if width > height else "vertical 9:16 cinematic shot"

    camera_angles = (
        "dramatic low-angle close-up",
        "claustrophobic over-the-shoulder perspective",
        "wide tense establishing view",
        "macro high-contrast equipment detail shot",
        "dramatic spotlight beam silhouette",
        "gritty subterranean tracking angle",
        "sweeping extreme environment vista",
    )
    angle_hint = camera_angles[idx % len(camera_angles)]

    if visual_prompt:
        parts = [STYLE_PREFIX, aspect_phrase, visual_prompt, setting_desc, mood_desc]
    else:
        parts = [STYLE_PREFIX, aspect_phrase, angle_hint, narration_text, setting_desc, mood_desc]

    prompt = ", ".join(p for p in parts if p)
    if len(prompt) > 540:
        prompt = prompt[:540].rsplit(",", 1)[0].strip(" ,")
    return prompt


def detect_image_format(data: bytes) -> str | None:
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
        pass


def save_as_jpeg(
    raw_bytes: bytes,
    fmt: str,
    out_path: Path,
    width: int = SHOT_WIDTH,
    height: int = SHOT_HEIGHT,
    crop_bottom_ratio: float = 0.0,
) -> None:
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


def render_fallback_survival_jpeg(
    out_path: Path,
    shot_idx: int,
    palette: str,
    width: int = SHOT_WIDTH,
    height: int = SHOT_HEIGHT,
) -> None:
    """Dark atmospheric fallback JPEG only for explicit --offline-smoke runs."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    palette_colors = {
        "cave_diving": (28, 72, 86),
        "everest_ridge": (42, 64, 98),
        "deep_sea": (18, 48, 78),
        "arctic_ice": (52, 84, 112),
        "desert_canyon": (108, 62, 34),
        "underground_mine": (84, 58, 30),
    }
    r, g, b = palette_colors.get(palette, (28, 72, 86))
    cx = int(width * (0.42 + (shot_idx % 3) * 0.08))
    cy = int(height * (0.36 + (shot_idx % 2) * 0.12))

    expr_r = f"clip(6+{r}*exp(-((X-{cx})*(X-{cx})+(Y-{cy})*(Y-{cy}))/220000),0,255)"
    expr_g = f"clip(9+{g}*exp(-((X-{cx})*(X-{cx})+(Y-{cy})*(Y-{cy}))/220000),0,255)"
    expr_b = f"clip(14+{b}*exp(-((X-{cx})*(X-{cx})+(Y-{cy})*(Y-{cy}))/220000),0,255)"

    proc = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"nullsrc=s={width}x{height}:d=0.04,geq=r='{expr_r}':g='{expr_g}':b='{expr_b}'",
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


def _wait_cooldown(rate_state: dict[str, Any], skip_cooldown: bool) -> None:
    if skip_cooldown:
        return
    now = time.monotonic()
    next_ts = float(rate_state.get("next_ts", 0.0))
    if next_ts > now:
        wait_s = next_ts - now
        log(f"Cooldown: waiting {wait_s:.1f}s before next Pollinations request...")
        time.sleep(wait_s)


def fetch_hf_shot(
    prompt: str,
    seed: int,
    out_path: Path,
    hf_token: str,
    width: int = SHOT_WIDTH,
    height: int = SHOT_HEIGHT,
    timeout_sec: int = 75,
) -> str:
    """Fallback via Hugging Face Inference API (black-forest-labs/FLUX.1-schnell)."""
    endpoints = (
        ("https://router.huggingface.co/hf-inference/models/black-forest-labs/FLUX.1-schnell", "hf:flux-1-schnell"),
        ("https://api-inference.huggingface.co/models/black-forest-labs/FLUX.1-schnell", "hf:flux-1-schnell-legacy"),
    )
    headers = {
        "Authorization": f"Bearer {hf_token}",
        "Content-Type": "application/json",
        "Accept": "image/jpeg,image/png,image/webp",
        "User-Agent": "ZeroMargin/2.0",
    }
    payload = json.dumps({
        "inputs": prompt,
        "parameters": {"width": width, "height": height, "num_inference_steps": 4, "seed": seed % 2_147_483_647},
    }).encode("utf-8")

    last_err: Exception | None = None
    for url, label in endpoints:
        for attempt in range(1, 3):
            try:
                req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                    raw = resp.read()
                fmt = detect_image_format(raw)
                if not fmt:
                    raise RuntimeError(f"Non-image HF payload ({len(raw)} bytes)")
                save_as_jpeg(raw, fmt, out_path, width=width, height=height)
                return label
            except urllib.error.HTTPError as exc:
                last_err = exc
                err_txt = ""
                try:
                    err_txt = exc.read().decode("utf-8", "replace")[:200]
                except Exception:
                    pass
                log(f"WARN HF {label} ({out_path.name}, attempt {attempt}): HTTP {exc.code} {err_txt}")
                if exc.code in (401, 403, 404, 410):
                    break
                time.sleep(4.0 * attempt)
            except Exception as exc:
                last_err = exc
                log(f"WARN HF {label} ({out_path.name}, attempt {attempt}): {exc}")
                time.sleep(3.0 * attempt)
    raise RuntimeError(f"All HF attempts failed for {out_path.name}: {last_err}")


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
    """Generate a cinematic frame via Cloudflare Workers AI (10,000 free neurons/day, auto-resets daily)."""
    cf_w, cf_h = (1344, 768) if width > height else (768, 1344)
    models = [
        ("@cf/leonardo/lucid-origin", {"prompt": prompt, "width": cf_w, "height": cf_h, "seed": seed % 2_147_483_647}),
        ("@cf/black-forest-labs/flux-1-schnell", {"prompt": prompt, "steps": 6}),
    ]
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "ZeroMargin/2.0",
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
    """Fetch a 9:16 / 16:9 frame from Pollinations locked strictly to model=flux."""
    encoded = urllib.parse.quote(prompt, safe="")
    api_key = os.environ.get("POLLINATIONS_API_KEY", "").strip()
    has_api_key = bool(api_key)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ZeroMargin/2.0",
        "Accept": "image/jpeg,image/png,image/webp,image/*,*/*;q=0.8",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    attempts_plan = []
    if allow_gen and has_api_key and not rate_state.get("skip_gen_pollinations"):
        attempts_plan.append(
            ("https://gen.pollinations.ai/image/{encoded}?width={w}&height={h}&model=flux&nologo=true&seed={s}", "flux", 3, timeout_sec, width, height, True)
        )
    if allow_legacy:
        attempts_plan.append(
            ("https://image.pollinations.ai/prompt/{encoded}?width={w}&height={h}&model=flux&nologo=true&seed={s}", "flux-legacy", 4, max(60, timeout_sec), width, height, False)
        )

    last_err: Exception | None = None
    for url_tpl, model, attempts, t_out, req_w, req_h, is_gen_endpoint in attempts_plan:
        if is_gen_endpoint and rate_state.get("skip_gen_pollinations"):
            continue
        for attempt in range(1, attempts + 1):
            skip_cd = bool(has_api_key and is_gen_endpoint)
            _wait_cooldown(rate_state, skip_cd)
            url = url_tpl.format(encoded=encoded, w=req_w, h=req_h, s=seed)
            req_headers = dict(headers)
            if not is_gen_endpoint and rate_state.get("skip_legacy_auth"):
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
                        rate_state["skip_legacy_auth"] = True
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


def _pick_closest_saved_shot(saved_shots: list[dict[str, Any]], target_idx: int) -> dict[str, Any]:
    return saved_shots[target_idx % len(saved_shots)]


def generate_storybook_shots(
    script_path: Path = DEFAULT_SCRIPT_PATH,
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
    shots_dir: Path = DEFAULT_SHOTS_DIR,
    allow_fallback: bool = False,
    width: int = SHOT_WIDTH,
    height: int = SHOT_HEIGHT,
) -> dict[str, Any]:
    """Generate shot_0.jpg..shot_{N-1}.jpg and write assets_manifest.json."""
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

    title = str(script_data.get("title") or "Zero Margin Survival Case").strip()
    series = str(script_data.get("series") or "Extreme Survival").strip()
    palette = str(script_data.get("theme_palette") or "cave_diving").strip()

    seed_src = f"{script_data.get('sr_no', '')}|{series}|{title}"
    seed_base = int(hashlib.sha256(seed_src.encode("utf-8")).hexdigest()[:8], 16) % 1_000_000

    env_cooldown = os.environ.get("POLLINATIONS_COOLDOWN_SEC", "").strip()
    base_cooldown = float(env_cooldown) if env_cooldown else DEFAULT_COOLDOWN_SEC
    rate_state: dict[str, Any] = {"next_ts": 0.0, "cooldown": max(0.0, base_cooldown)}

    max_unique_shots = _resolve_max_unique_shots(len(raw_scenes))
    log(
        f"Case has {len(raw_scenes)} shots; MAX_UNIQUE_AI_SHOTS={max_unique_shots} ({width}x{height})."
    )

    shot_scenes: list[dict[str, Any]] = []
    saved_unique_shots: list[dict[str, Any]] = []
    pollinations_quota_hit = False

    has_pollinations_key = bool(os.environ.get("POLLINATIONS_API_KEY", "").strip())
    hf_token = (os.environ.get("HF_TOKEN") or os.environ.get("HUGGINGFACE_TOKEN") or "").strip()
    cf_account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    cf_token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    cf_email = os.environ.get("CLOUDFLARE_EMAIL", "").strip()

    for idx, shot in enumerate(raw_scenes):
        prompt = build_shot_prompt(script_data, shot, idx, width=width, height=height)
        seed = seed_base + idx * 137 + 17
        out_path = shots_dir / f"shot_{idx}.jpg"
        bg_setting = str(shot.get("bg_setting") or palette).strip()

        if idx >= max_unique_shots and saved_unique_shots:
            donor = _pick_closest_saved_shot(saved_unique_shots, idx)
            donor_path = Path(donor["image_path"])
            shutil.copyfile(donor_path, out_path)
            model_used = f"cycled:{donor_path.name}"
        elif pollinations_quota_hit and saved_unique_shots:
            donor = _pick_closest_saved_shot(saved_unique_shots, idx)
            donor_path = Path(donor["image_path"])
            shutil.copyfile(donor_path, out_path)
            model_used = f"reused-402:{donor_path.name}"
        else:
            log(f"Generating {out_path.name} ({idx + 1}/{len(raw_scenes)}, setting={bg_setting})...")
            model_used = None

            # 1) Pollinations gen.pollinations.ai strictly locked to model=flux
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
                    log(f"WARN gen.pollinations.ai (flux) skipped for {out_path.name} ({exc}).")

            # 2) Hugging Face Inference API fallback (HF_TOKEN)
            if model_used is None and hf_token and not rate_state.get("skip_hf"):
                try:
                    model_used = fetch_hf_shot(
                        prompt,
                        seed,
                        out_path,
                        hf_token=hf_token,
                        width=width,
                        height=height,
                    )
                except Exception as exc:
                    log(f"WARN HF fallback failed for {out_path.name} ({exc}).")
                    if any(tok in str(exc) for tok in ("401", "403", "402")):
                        rate_state["skip_hf"] = True

            # 3) Cloudflare Workers AI permanent daily-free fallback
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
                    log(f"WARN Cloudflare failed for {out_path.name} ({exc}).")
                    if any(tok in str(exc) for tok in ("401", "403", "429")):
                        rate_state["skip_cloudflare"] = True

            # 4) Legacy Pollinations model=flux fallback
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
                        donor = _pick_closest_saved_shot(saved_unique_shots, idx)
                        donor_path = Path(donor["image_path"])
                        shutil.copyfile(donor_path, out_path)
                        model_used = f"fallback-reuse:{donor_path.name}"
                        log(f"WARN Reusing saved shot {donor_path.name} -> {out_path.name} ({exc}).")
                    elif allow_fallback:
                        log(f"WARN Remote image backends unavailable ({exc}); generating offline survival frame for {out_path.name}")
                        render_fallback_survival_jpeg(out_path, idx, bg_setting, width=width, height=height)
                        model_used = "offline-fallback"
                    else:
                        raise

        validate_jpeg_file(out_path)
        abs_path = str(out_path.resolve())
        log(f"Saved {out_path.name} ({out_path.stat().st_size} bytes, model={model_used})")

        entry = {
            "shot_index": idx,
            "sceneIndex": int(shot.get("sceneIndex", idx)),
            "character_key": "explorer",
            "emotion": str(shot.get("emotion") or "tense"),
            "action_preset": str(shot.get("action_preset") or "push_in"),
            "bg_setting": bg_setting,
            "prompt": prompt,
            "model": model_used,
            "image_path": abs_path,
        }
        shot_scenes.append(entry)
        if not str(model_used).startswith(("cycled:", "reused-402:", "fallback-reuse:")):
            saved_unique_shots.append(entry)

    all_shot_paths = [s["image_path"] for s in shot_scenes]
    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "title": title,
        "series": series,
        "theme_palette": palette,
        "cover_path": all_shot_paths[0],
        "cover_source": f"{shot_scenes[0]['model']}_shot_0",
        "shot_scenes": shot_scenes,
    }

    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log(f"Updated {manifest_path} with {len(shot_scenes)} survival documentary shots.")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Zero Margin 9:16 / 16:9 cinematic survival documentary frames")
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
