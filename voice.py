#!/usr/bin/env python3
"""Zero Margin — Deep US Documentary Narration & Tension Audio Engine (voice.py).

Synthesizes per-scene narration via Edge-TTS (deep US male narrator:
en-US-AndrewNeural -> en-US-ChristopherNeural -> en-US-GuyNeural -> en-US-EricNeural
-> gTTS; FFmpeg synthetic only when --synthetic is explicitly passed), starts voiceover
immediately at 0.05s with zero dead air, targets tight 22-28s Shorts runtime,
masters voice at -15 LUFS, verifies audible volume via volumedetect, and mixes
with a dark ambient survival drone + subtle Frame-1 sub/whoosh hit into audio/mix.m4a.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import inspect
import json
import math
import os
import random
import re
import shutil
import struct
import subprocess
import tempfile
import time
import wave
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
DATA_DIR = ROOT_DIR / "data"
AUDIO_DIR = ROOT_DIR / "audio"
DEFAULT_SCRIPT_PATH = DATA_DIR / "script.json"
LINES_PATH = DATA_DIR / "lines.json"
MIX_PATH = AUDIO_DIR / "mix.m4a"
NARRATION_PATH = AUDIO_DIR / "narration.wav"

SAMPLE_RATE = 48000
DEFAULT_TTS_VOICE = os.environ.get("TTS_VOICE", "en-US-AndrewNeural").strip() or "en-US-AndrewNeural"
FALLBACK_EDGE_VOICES = [
    "en-US-AndrewNeural",
    "en-US-ChristopherNeural",
    "en-US-GuyNeural",
    "en-US-EricNeural",
]
EDGE_VOICES = [DEFAULT_TTS_VOICE] + [v for v in FALLBACK_EDGE_VOICES if v != DEFAULT_TTS_VOICE]
EDGE_RATE = os.environ.get("TTS_RATE", "+8%").strip() or "+8%"
EDGE_PITCH = os.environ.get("TTS_PITCH", "-4Hz").strip() or "-4Hz"

TARGET_MIN_DURATION = 21.5
TARGET_MAX_DURATION = 28.5


def log(msg: str) -> None:
    ts = dt.datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [voice] {msg}", flush=True)


def run_ffmpeg(args: list[str]) -> None:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg error ({' '.join(args[:6])}): {proc.stderr.strip()}")


def probe_audio_duration(path: Path) -> float:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed on {path}: {proc.stderr.strip()}")
    try:
        return float(proc.stdout.strip())
    except ValueError as exc:
        raise RuntimeError(f"Invalid ffprobe duration for {path}: {proc.stdout!r}") from exc


def verify_audio_audible(
    path: Path,
    min_duration: float = 10.0,
    min_mean_db: float = -40.0,
    label: str = "audio",
) -> dict[str, float]:
    if not path.is_file() or path.stat().st_size < 1024:
        raise RuntimeError(f"Missing or empty {label} audio file: {path}")

    duration = probe_audio_duration(path)
    if duration <= min_duration:
        raise RuntimeError(
            f"{label} duration {duration:.2f}s is not greater than required {min_duration:.1f}s ({path})"
        )

    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True,
        text=True,
    )
    output = f"{proc.stdout}\n{proc.stderr}"
    m_mean = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", output)
    m_max = re.search(r"max_volume:\s*([-\d.]+)\s*dB", output)
    if not m_mean:
        raise RuntimeError(
            f"ffmpeg volumedetect failed to report mean_volume for {label} ({path}); track may be silent/corrupt."
        )

    mean_db = float(m_mean.group(1))
    max_db = float(m_max.group(1)) if m_max else mean_db
    if mean_db <= min_mean_db:
        raise RuntimeError(
            f"{label} failed audible volume check: mean_volume={mean_db:.1f} dB <= {min_mean_db:.1f} dB ({path})"
        )

    log(f"Verified {label}: duration={duration:.2f}s, mean_volume={mean_db:.1f} dB, max_volume={max_db:.1f} dB")
    return {"duration": duration, "mean_volume": mean_db, "max_volume": max_db}


def wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as wf:
        return wf.getnframes() / float(wf.getframerate())


def build_proportional_word_timings(narration: str, total_dur: float) -> list[dict[str, Any]]:
    tokens = [t for t in narration.strip().split() if t]
    if not tokens:
        return []
    weights = [max(2.0, len(re.sub(r"[^A-Za-z0-9]", "", t)) + (1.2 if t[-1] in ".!?," else 0.0)) for t in tokens]
    weight_sum = sum(weights)
    usable_start = min(0.02, total_dur * 0.04)
    usable_dur = max(0.05, total_dur - usable_start - min(0.03, total_dur * 0.04))
    cursor = usable_start
    result: list[dict[str, Any]] = []
    for token, w in zip(tokens, weights):
        dur = usable_dur * (w / weight_sum)
        start = round(cursor, 3)
        end = round(min(total_dur, cursor + dur), 3)
        if end <= start:
            end = round(start + 0.05, 3)
        result.append({"word": token, "start": start, "end": end})
        cursor += dur
    return result


def align_boundaries_to_tokens(
    narration: str,
    boundaries: list[dict[str, Any]],
    trimmed_dur: float,
) -> list[dict[str, Any]]:
    tokens = [t for t in narration.strip().split() if t]
    if not tokens:
        return []
    if not boundaries:
        return build_proportional_word_timings(narration, trimmed_dur)

    clean_bounds: list[dict[str, Any]] = []
    for b in boundaries:
        s = max(0.0, min(trimmed_dur, float(b["start"])))
        e = max(s + 0.03, min(trimmed_dur, float(b["end"])))
        clean_bounds.append({"text": str(b.get("text", "")).strip(), "start": s, "end": e})

    if len(clean_bounds) == len(tokens):
        return [
            {
                "word": tok,
                "start": round(b["start"], 3),
                "end": round(max(b["start"] + 0.04, b["end"]), 3),
            }
            for tok, b in zip(tokens, clean_bounds)
        ]

    aligned: list[dict[str, Any]] = []
    b_idx = 0
    for idx, tok in enumerate(tokens):
        norm_tok = re.sub(r"[^a-z0-9]", "", tok.lower())
        if b_idx < len(clean_bounds):
            start_t = clean_bounds[b_idx]["start"]
            end_t = clean_bounds[b_idx]["end"]
            accum = re.sub(r"[^a-z0-9]", "", clean_bounds[b_idx]["text"].lower())
            b_idx += 1
            while norm_tok and len(accum) < len(norm_tok) and b_idx < len(clean_bounds):
                end_t = clean_bounds[b_idx]["end"]
                accum += re.sub(r"[^a-z0-9]", "", clean_bounds[b_idx]["text"].lower())
                b_idx += 1
            aligned.append({"word": tok, "start": round(start_t, 3), "end": round(max(start_t + 0.04, end_t), 3)})
        else:
            prev_end = aligned[-1]["end"] if aligned else 0.0
            remaining_tokens = len(tokens) - idx
            rem_dur = max(0.05 * remaining_tokens, trimmed_dur - prev_end)
            step = rem_dur / remaining_tokens
            aligned.append(
                {
                    "word": tok,
                    "start": round(prev_end, 3),
                    "end": round(min(trimmed_dur, prev_end + step), 3),
                }
            )
    return aligned


def detect_speech_bounds(wav_path: Path, threshold: int = 240) -> tuple[float, float]:
    with wave.open(str(wav_path), "rb") as wf:
        rate = wf.getframerate()
        channels = wf.getnchannels()
        raw = wf.readframes(wf.getnframes())

    total_samples = len(raw) // 2
    if total_samples == 0:
        return 0.0, 0.2

    samples = struct.unpack(f"<{total_samples}h", raw)
    step = max(1, channels)

    first_idx = None
    last_idx = None
    for i in range(0, total_samples, step):
        if abs(samples[i]) >= threshold:
            frame_idx = i // step
            if first_idx is None:
                first_idx = frame_idx
            last_idx = frame_idx

    total_dur = (total_samples // step) / float(rate)
    if first_idx is None or last_idx is None:
        return 0.0, total_dur

    trim_start = max(0.0, (first_idx / float(rate)) - 0.015)
    trim_end = min(total_dur, (last_idx / float(rate)) + 0.035)
    if trim_end - trim_start < 0.25:
        return 0.0, total_dur
    return trim_start, trim_end


def trim_scene_audio(
    src_audio: Path,
    dest_wav: Path,
    raw_boundaries: list[dict[str, Any]],
    narration: str,
) -> tuple[float, list[dict[str, Any]]]:
    decoded = dest_wav.with_suffix(".decoded.wav")
    run_ffmpeg(["-i", str(src_audio), "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(decoded)])

    trim_start, trim_end = detect_speech_bounds(decoded)
    trimmed_dur_est = max(0.25, trim_end - trim_start)
    fade_out_start = max(0.0, trimmed_dur_est - 0.012)

    run_ffmpeg(
        [
            "-i",
            str(decoded),
            "-af",
            (
                f"atrim=start={trim_start:.4f}:end={trim_end:.4f},"
                "asetpts=PTS-STARTPTS,"
                f"afade=t=in:st=0:d=0.006,afade=t=out:st={fade_out_start:.4f}:d=0.012"
            ),
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            "-c:a",
            "pcm_s16le",
            str(dest_wav),
        ]
    )
    decoded.unlink(missing_ok=True)

    actual_dur = wav_duration(dest_wav)
    shifted = [
        {
            "text": b["text"],
            "start": b["start"] - trim_start,
            "end": b["end"] - trim_start,
        }
        for b in raw_boundaries
        if (b["end"] - trim_start) > 0.0 and (b["start"] - trim_start) < actual_dur
    ]
    words = align_boundaries_to_tokens(narration, shifted, actual_dur)
    return actual_dur, words


async def synthesize_edge_scene(text: str, voice: str, out_mp3: Path) -> list[dict[str, Any]]:
    import edge_tts

    sig = inspect.signature(edge_tts.Communicate.__init__).parameters
    kwargs: dict[str, Any] = {
        "rate": EDGE_RATE,
        "pitch": EDGE_PITCH,
    }
    if "boundary" in sig:
        kwargs["boundary"] = "WordBoundary"
    if "connect_timeout" in sig:
        kwargs["connect_timeout"] = 8
    if "receive_timeout" in sig:
        kwargs["receive_timeout"] = 25

    communicate = edge_tts.Communicate(text, voice, **kwargs)
    boundaries: list[dict[str, Any]] = []
    with open(out_mp3, "wb") as audio_file:
        async for chunk in communicate.stream():
            ctype = chunk.get("type")
            if ctype == "audio":
                audio_file.write(chunk["data"])
            elif ctype == "WordBoundary":
                start = float(chunk["offset"]) / 1e7
                dur = float(chunk["duration"]) / 1e7
                boundaries.append({"text": chunk.get("text", ""), "start": start, "end": start + max(0.04, dur)})
    if not out_mp3.is_file() or out_mp3.stat().st_size < 500:
        raise RuntimeError(f"Edge-TTS produced empty audio for voice {voice}")
    return boundaries


def synthesize_gtts_scene(text: str, out_mp3: Path) -> list[dict[str, Any]]:
    from gtts import gTTS

    tts = gTTS(text=text, lang="en", tld="com", slow=False)
    tts.save(str(out_mp3))
    if not out_mp3.is_file() or out_mp3.stat().st_size < 500:
        raise RuntimeError("gTTS produced empty audio")
    return []


def synthesize_ffmpeg_synthetic_scene(text: str, out_wav: Path, seed: int = 0) -> list[dict[str, Any]]:
    tokens = [t for t in text.strip().split() if t] or ["survival"]
    rng = random.Random(seed + sum(ord(c) for c in text))
    word_durs: list[float] = []
    for tok in tokens:
        syllable_est = max(1, len(re.sub(r"[^aeiouyAEIOUY]", "", tok)))
        dur = min(0.45, max(0.20, 0.18 + syllable_est * 0.075 + rng.uniform(-0.02, 0.02)))
        word_durs.append(dur)

    gap = 0.04
    total_dur = sum(word_durs) + gap * max(0, len(tokens) - 1) + 0.04
    boundaries: list[dict[str, Any]] = []
    env_terms: list[str] = []
    cursor = 0.02
    for idx, (tok, dur) in enumerate(zip(tokens, word_durs)):
        s, e = cursor, cursor + dur
        boundaries.append({"text": tok, "start": s, "end": e})
        mid = (s + e) * 0.5
        half = max(0.05, dur * 0.5)
        freq = 128 + (idx % 4) * 14
        env_terms.append(
            f"between(t,{s:.3f},{e:.3f})*(1-pow((t-{mid:.3f})/{half:.3f},2))*"
            f"(0.6*sin(2*PI*{freq}*t)+0.3*sin(2*PI*{freq*2}*t))"
        )
        cursor = e + gap

    expr = "0.30*(" + "+".join(env_terms) + ")"
    run_ffmpeg(
        [
            "-f", "lavfi", "-i", f"aevalsrc='{expr}':s={SAMPLE_RATE}:d={total_dur:.3f}",
            "-af", "lowpass=f=1400,highpass=f=70",
            "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(out_wav),
        ]
    )
    return boundaries


def apply_atempo_scene(wav_path: Path, tempo: float, words: list[dict[str, Any]]) -> tuple[float, list[dict[str, Any]]]:
    if abs(tempo - 1.0) < 0.005:
        return wav_duration(wav_path), words
    tmp = wav_path.with_suffix(".tempo.wav")
    run_ffmpeg(
        [
            "-i", str(wav_path), "-af", f"atempo={tempo:.5f}",
            "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(tmp),
        ]
    )
    shutil.move(str(tmp), str(wav_path))
    new_dur = wav_duration(wav_path)
    scaled_words = [
        {
            "word": w["word"],
            "start": round(min(new_dur, w["start"] / tempo), 3),
            "end": round(min(new_dur, max((w["start"] / tempo) + 0.04, w["end"] / tempo)), 3),
        }
        for w in words
    ]
    return new_dur, scaled_words


def write_silence_wav(path: Path, duration_sec: float, channels: int = 1) -> None:
    n_frames = max(1, int(round(duration_sec * SAMPLE_RATE)))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(b"\x00\x00" * n_frames * channels)


def synthesize_background_bed(out_wav: Path, total_duration: float, palette: str) -> None:
    """Synthesize a dark brooding survival documentary sub-drone + low wind/cave ambience (48kHz)."""
    n_frames = int(round(total_duration * SAMPLE_RATE))
    roots = {
        "cave_diving": 55.0,
        "everest_ridge": 61.74,
        "deep_sea": 49.0,
        "arctic_ice": 58.27,
        "desert_canyon": 65.41,
        "underground_mine": 51.91,
    }
    base_f = roots.get(palette, 55.0)
    rng = random.Random(2026)
    lp_l = 0.0
    lp_r = 0.0
    fade_out_samples = int(1.0 * SAMPLE_RATE)

    pcm = bytearray(n_frames * 4)
    for i in range(n_frames):
        t = i / float(SAMPLE_RATE)
        lfo = 0.65 + 0.35 * math.sin(2.0 * math.pi * 0.22 * t)
        pulse = 0.72 + 0.28 * math.sin(2.0 * math.pi * 0.85 * t)
        drone = (
            0.22 * math.sin(2.0 * math.pi * base_f * t)
            + 0.14 * math.sin(2.0 * math.pi * (base_f * 1.498) * t)
            + 0.08 * math.sin(2.0 * math.pi * (base_f * 2.0) * t)
        ) * lfo * pulse

        # Filtered cave/wind rumble
        wn_l = rng.uniform(-1.0, 1.0)
        wn_r = rng.uniform(-1.0, 1.0)
        lp_l = lp_l * 0.992 + wn_l * 0.008
        lp_r = lp_r * 0.992 + wn_r * 0.008

        env = 1.0
        if i > n_frames - fade_out_samples:
            env = max(0.0, (n_frames - i) / float(fade_out_samples))

        lv = max(-0.95, min(0.95, (drone + lp_l * 0.32) * env))
        rv = max(-0.95, min(0.95, (drone + lp_r * 0.32) * env))
        struct.pack_into("<hh", pcm, i * 4, int(lv * 32767.0), int(rv * 32767.0))

    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(bytes(pcm))


def synthesize_sfx_track(out_wav: Path, total_duration: float, lines: list[dict[str, Any]]) -> None:
    """Synthesize Frame-1 tension impact + documentary SFX cues (BOOM!, THUD!, HEARTBEAT!, WHOOSH!, PING!, SNAP!)."""
    n_frames = int(round(total_duration * SAMPLE_RATE))
    left = [0.0] * n_frames
    right = [0.0] * n_frames
    rng = random.Random(77)

    def add_sub_hit(start_sec: float, start_f: float, end_f: float, dur_sec: float, amp: float) -> None:
        s_idx = max(0, int(start_sec * SAMPLE_RATE))
        length = min(n_frames - s_idx, int(dur_sec * SAMPLE_RATE))
        phase = 0.0
        for k in range(length):
            t_k = k / float(SAMPLE_RATE)
            frac = k / float(max(1, length))
            f_inst = start_f + (end_f - start_f) * (frac ** 0.55)
            phase += 2.0 * math.pi * f_inst / SAMPLE_RATE
            env = min(1.0, k / (0.004 * SAMPLE_RATE)) * math.exp(-t_k * (5.2 / max(0.15, dur_sec)))
            val = amp * env * math.sin(phase)
            left[s_idx + k] += val
            right[s_idx + k] += val

    def add_whoosh(start_sec: float, dur_sec: float, amp: float) -> None:
        s_idx = max(0, int(start_sec * SAMPLE_RATE))
        length = min(n_frames - s_idx, int(dur_sec * SAMPLE_RATE))
        lp = 0.0
        for k in range(length):
            frac = k / float(max(1, length))
            wn = rng.uniform(-1.0, 1.0)
            lp = lp * 0.88 + wn * 0.12
            env = math.sin(math.pi * frac)
            val = amp * env * lp
            left[s_idx + k] += val
            right[s_idx + k] += val

    def add_ping(start_sec: float, freq: float, dur_sec: float, amp: float) -> None:
        s_idx = max(0, int(start_sec * SAMPLE_RATE))
        length = min(n_frames - s_idx, int(dur_sec * SAMPLE_RATE))
        for k in range(length):
            t_k = k / float(SAMPLE_RATE)
            env = min(1.0, k / (0.004 * SAMPLE_RATE)) * math.exp(-t_k * 6.5)
            val = amp * env * math.sin(2.0 * math.pi * freq * t_k)
            left[s_idx + k] += val * 0.9
            right[s_idx + k] += val

    # Guaranteed Frame-1 (0.00s) attention-grabbing sub-hit + air whoosh
    add_sub_hit(0.0, 140.0, 38.0, 0.36, 0.55)
    add_whoosh(0.0, 0.24, 0.35)

    for idx, line in enumerate(lines):
        cue = str(line.get("sfx_cue", "")).strip().upper()
        t0 = float(line["start"])
        if cue == "BOOM!":
            add_sub_hit(t0, 120.0, 32.0, 0.48, 0.50)
        elif cue == "THUD!":
            add_sub_hit(t0, 95.0, 36.0, 0.32, 0.42)
        elif cue == "HEARTBEAT!":
            add_sub_hit(t0, 68.0, 40.0, 0.16, 0.38)
            add_sub_hit(t0 + 0.20, 62.0, 38.0, 0.18, 0.30)
        elif cue == "WHOOSH!":
            add_whoosh(t0, 0.28, 0.30)
        elif cue == "PING!":
            add_ping(t0, 1180.0, 0.42, 0.22)
        elif cue == "SNAP!":
            add_sub_hit(t0, 420.0, 70.0, 0.12, 0.38)
            add_whoosh(t0, 0.10, 0.25)

    pcm = bytearray(n_frames * 4)
    for i in range(n_frames):
        li = int(max(-0.95, min(0.95, left[i])) * 32767.0)
        ri = int(max(-0.95, min(0.95, right[i])) * 32767.0)
        struct.pack_into("<hh", pcm, i * 4, li, ri)

    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(bytes(pcm))


def synthesize_all_scenes(
    scenes: list[dict[str, Any]],
    work_dir: Path,
    force_synthetic: bool,
) -> tuple[list[Path], list[list[dict[str, Any]]], str]:
    scene_wavs: list[Path] = []
    scene_words: list[list[dict[str, Any]]] = []

    backends: list[tuple[str, str]] = []
    if force_synthetic:
        backends.append(("synthetic", "ffmpeg-synthetic"))
    else:
        for v in EDGE_VOICES:
            backends.append(("edge", v))
        backends.append(("gtts", "gTTS-en"))

    chosen_backend: tuple[str, str] | None = None
    voice_used_label = "ffmpeg-synthetic" if force_synthetic else DEFAULT_TTS_VOICE

    for idx, scene in enumerate(scenes):
        narration = str(scene.get("narration") or scene.get("text") or "").strip()
        if not narration:
            raise ValueError(f"Scene {idx} has empty narration text.")
        trimmed_wav = work_dir / f"scene_{idx:02d}.wav"
        raw_mp3 = work_dir / f"scene_{idx:02d}_raw.mp3"
        raw_wav = work_dir / f"scene_{idx:02d}_raw.wav"
        raw_bounds: list[dict[str, Any]] = []
        src_path: Path | None = None

        candidate_order = (
            [chosen_backend] + [b for b in backends if b != chosen_backend]
            if chosen_backend is not None
            else backends
        )

        last_err: Exception | None = None
        for kind, name in candidate_order:
            attempts = 1 if kind == "synthetic" else 3
            for attempt in range(1, attempts + 1):
                try:
                    if kind == "edge":
                        raw_bounds = asyncio.run(
                            asyncio.wait_for(
                                synthesize_edge_scene(narration, name, raw_mp3),
                                timeout=30.0,
                            )
                        )
                        src_path = raw_mp3
                    elif kind == "gtts":
                        raw_bounds = synthesize_gtts_scene(narration, raw_mp3)
                        src_path = raw_mp3
                    else:
                        raw_bounds = synthesize_ffmpeg_synthetic_scene(narration, raw_wav, seed=idx * 31)
                        src_path = raw_wav

                    chosen_backend = (kind, name)
                    voice_used_label = f"edge-tts:{name}" if kind == "edge" else name
                    break
                except Exception as exc:
                    last_err = exc
                    log(f"Scene {idx} TTS backend ({kind}:{name}, attempt {attempt}/{attempts}) failed: {exc}")
                    if attempt < attempts:
                        time.sleep(1.2 * attempt)
            if src_path is not None:
                break

        if src_path is None:
            raise RuntimeError(f"TTS narration synthesis failed for scene {idx}: {last_err}")

        dur, words = trim_scene_audio(src_path, trimmed_wav, raw_bounds, narration)
        if dur < 0.25:
            raise RuntimeError(f"Scene {idx} produced abnormally short audio ({dur:.3f}s)")
        scene_wavs.append(trimmed_wav)
        scene_words.append(words)
        log(f"Scene {idx} ({voice_used_label}): {dur:.2f}s, {len(words)} words")

    return scene_wavs, scene_words, voice_used_label


def fit_timeline_and_build_voice(
    scenes: list[dict[str, Any]],
    scene_wavs: list[Path],
    scene_words: list[list[dict[str, Any]]],
    work_dir: Path,
    long_mode: bool = False,
) -> tuple[Path, list[dict[str, Any]], float]:
    """Start voice at exact 0.05s with zero dead silence; clamp Shorts to 22-28s unless long_mode=True."""
    durs = [wav_duration(p) for p in scene_wavs]
    n = len(scenes)
    intro_pad = 0.05
    outro_pad = 0.35 if long_mode else 0.18
    if long_mode:
        gaps = [0.35 if i == n - 2 else 0.28 for i in range(max(0, n - 1))]
    else:
        gaps = [0.22 if i == n - 2 else 0.14 for i in range(max(0, n - 1))]

    total = intro_pad + sum(durs) + sum(gaps) + outro_pad
    log(f"Initial timeline duration: {total:.2f}s (speech={sum(durs):.2f}s, long_mode={long_mode})")

    if not long_mode:
        if total < TARGET_MIN_DURATION:
            target_speech = 22.8 - intro_pad - sum(gaps) - outro_pad
            tempo = max(0.86, sum(durs) / max(1.0, target_speech))
            if tempo < 0.995:
                log(f"Applying gentle atempo={tempo:.3f} to fit 22-28s range.")
                for i in range(n):
                    durs[i], scene_words[i] = apply_atempo_scene(scene_wavs[i], tempo, scene_words[i])
            total = intro_pad + sum(durs) + sum(gaps) + outro_pad
            if total < TARGET_MIN_DURATION:
                outro_pad += (TARGET_MIN_DURATION + 0.3) - total

        elif total > TARGET_MAX_DURATION:
            gaps = [0.14 if i == n - 2 else 0.10 for i in range(max(0, n - 1))]
            total = intro_pad + sum(durs) + sum(gaps) + outro_pad
            if total > TARGET_MAX_DURATION:
                target_speech = 27.6 - intro_pad - sum(gaps) - outro_pad
                tempo = min(1.24, sum(durs) / max(1.0, target_speech))
                if tempo > 1.005:
                    log(f"Applying brisk atempo={tempo:.3f} to tighten into 22-28s.")
                    for i in range(n):
                        durs[i], scene_words[i] = apply_atempo_scene(scene_wavs[i], tempo, scene_words[i])

    concat_entries: list[Path] = []
    intro_wav = work_dir / "pad_intro.wav"
    write_silence_wav(intro_wav, intro_pad, channels=1)
    concat_entries.append(intro_wav)

    cursor = wav_duration(intro_wav)
    lines: list[dict[str, Any]] = []
    for i, scene in enumerate(scenes):
        actual_scene_dur = wav_duration(scene_wavs[i])
        concat_entries.append(scene_wavs[i])
        scene_start = cursor
        scene_end = cursor + actual_scene_dur

        shifted_words = [
            {
                "word": w["word"],
                "start": round(scene_start + w["start"], 3),
                "end": round(scene_start + w["end"], 3),
            }
            for w in scene_words[i]
        ]
        lines.append(
            {
                "sceneIndex": scene.get("sceneIndex", i),
                "start": round(scene_start, 3),
                "end": round(scene_end, 3),
                "narration": str(scene.get("narration") or scene.get("text") or ""),
                "character_key": "explorer",
                "emotion": scene.get("emotion", "tense"),
                "action_preset": scene.get("action_preset", "push_in"),
                "bg_setting": scene.get("bg_setting", "cave_diving"),
                "visual_prompt": scene.get("visual_prompt", ""),
                "caption_badge": scene.get("caption_badge", ""),
                "sfx_cue": scene.get("sfx_cue", ""),
                "words": shifted_words,
            }
        )
        cursor = scene_end

        if i < len(gaps):
            gap_wav = work_dir / f"gap_{i:02d}.wav"
            write_silence_wav(gap_wav, gaps[i], channels=1)
            concat_entries.append(gap_wav)
            cursor += wav_duration(gap_wav)

    outro_wav = work_dir / "pad_outro.wav"
    write_silence_wav(outro_wav, outro_pad, channels=1)
    concat_entries.append(outro_wav)
    total_duration = round(cursor + wav_duration(outro_wav), 3)

    concat_list_path = work_dir / "concat.txt"
    concat_list_path.write_text("\n".join(f"file '{p.resolve().as_posix()}'" for p in concat_entries) + "\n", encoding="utf-8")

    voice_raw_wav = work_dir / "voice_raw.wav"
    run_ffmpeg(
        [
            "-f", "concat", "-safe", "0", "-i", str(concat_list_path),
            "-ac", "2", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(voice_raw_wav),
        ]
    )
    log(f"Final timeline duration: {total_duration:.3f}s (VO starts at {intro_pad:.2f}s)")
    return voice_raw_wav, lines, total_duration


def master_and_mix_audio(
    voice_raw_wav: Path,
    total_duration: float,
    palette: str,
    lines: list[dict[str, Any]],
    work_dir: Path,
    out_m4a: Path,
    narration_out: Path = NARRATION_PATH,
) -> None:
    verify_audio_audible(voice_raw_wav, min_duration=10.0, min_mean_db=-40.0, label="raw narration")

    voice_master_wav = work_dir / "voice_master.wav"
    music_bed_wav = work_dir / "music_bed.wav"
    sfx_wav = work_dir / "sfx.wav"

    run_ffmpeg(
        [
            "-i", str(voice_raw_wav),
            "-af",
            (
                "highpass=f=70,"
                "equalizer=f=180:t=q:w=1.2:g=1.8,"
                "equalizer=f=3200:t=q:w=1.4:g=1.4,"
                "acompressor=threshold=-18dB:ratio=3.5:attack=8:release=120:makeup=3.5dB,"
                "loudnorm=I=-15:TP=-1.5:LRA=8"
            ),
            "-ac", "2", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(voice_master_wav),
        ]
    )

    narration_out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(voice_master_wav, narration_out)
    verify_audio_audible(narration_out, min_duration=10.0, min_mean_db=-40.0, label="mastered narration")

    synthesize_background_bed(music_bed_wav, total_duration, palette)
    synthesize_sfx_track(sfx_wav, total_duration, lines)

    fade_out_start = max(0.5, total_duration - 0.8)
    filter_complex = (
        "[0:a]asplit=2[v_sc][v_mix];"
        f"[1:a]afade=t=out:st={fade_out_start:.3f}:d=0.8,volume=0.20[bed_soft];"
        "[bed_soft][v_sc]sidechaincompress=threshold=0.014:ratio=6:attack=12:release=240:makeup=1[bed_ducked];"
        "[2:a]volume=0.38[sfx_lvl];"
        "[v_mix][bed_ducked][sfx_lvl]amix=inputs=3:duration=first:normalize=0,"
        "alimiter=limit=0.94[out]"
    )

    run_ffmpeg(
        [
            "-i", str(voice_master_wav),
            "-i", str(music_bed_wav),
            "-i", str(sfx_wav),
            "-filter_complex", filter_complex,
            "-map", "[out]",
            "-c:a", "aac", "-b:a", "192k", "-ar", str(SAMPLE_RATE), "-ac", "2", str(out_m4a),
        ]
    )
    verify_audio_audible(out_m4a, min_duration=10.0, min_mean_db=-40.0, label="mixed audio (mix.m4a)")
    log(f"Mastered and mixed audio to {out_m4a}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Zero Margin deep documentary voice & audio pipeline")
    parser.add_argument("--script", type=Path, default=DEFAULT_SCRIPT_PATH, help="Path to data/script.json")
    parser.add_argument("--fps", type=int, default=int(os.environ.get("RENDER_FPS", "30") or "30"), help="Target video FPS")
    parser.add_argument("--synthetic", action="store_true", help="Force FFmpeg synthetic speech fallback")
    parser.add_argument("--long", action="store_true", help="Disable 22-28s Shorts duration clamping for long-form videos")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not args.script.is_file():
        raise FileNotFoundError(f"Script file not found: {args.script}")

    script = json.loads(args.script.read_text(encoding="utf-8"))
    scenes = script.get("scenes", [])
    if not scenes and isinstance(script.get("lines"), list):
        scenes = [
            {
                "sceneIndex": i,
                "narration": ln if isinstance(ln, str) else ln.get("narration", ln.get("text", "")),
                "emotion": "tense",
                "action_preset": "push_in",
                "bg_setting": script.get("theme_palette", "cave_diving"),
            }
            for i, ln in enumerate(script["lines"])
        ]
    if not scenes:
        raise ValueError("Script JSON contains no scenes.")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="zero_margin_voice_") as tmp_dir:
        work_dir = Path(tmp_dir)
        scene_wavs, scene_words, voice_used = synthesize_all_scenes(
            scenes,
            work_dir,
            force_synthetic=bool(args.synthetic),
        )
        long_mode = bool(args.long or os.environ.get("LONG_MODE", "").strip().lower() in {"1", "true", "yes"})
        voice_raw_wav, lines, total_duration = fit_timeline_and_build_voice(
            scenes,
            scene_wavs,
            scene_words,
            work_dir,
            long_mode=long_mode,
        )
        master_and_mix_audio(
            voice_raw_wav,
            total_duration,
            script.get("theme_palette", "cave_diving"),
            lines,
            work_dir,
            MIX_PATH,
        )

    lines_payload = {
        "fps": int(args.fps),
        "total_duration": total_duration,
        "voice_used": voice_used,
        "title": script.get("title", ""),
        "theme_palette": script.get("theme_palette", "cave_diving"),
        "lines": lines,
    }
    LINES_PATH.write_text(json.dumps(lines_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log(f"Wrote {LINES_PATH} (total_duration={total_duration:.3f}s, scenes={len(lines)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
