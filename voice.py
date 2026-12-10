#!/usr/bin/env python3
"""WonderTale Kids — Narration & Soundtrack Engine (voice.py).

Synthesizes per-scene narration via Edge-TTS (en-US-AnaNeural -> en-US-AriaNeural
-> en-GB-MaisieNeural -> gTTS -> FFmpeg synthetic fallback) with subtle
emotion-aware prosody, trims silence cleanly, aligns WordBoundary timings to
target 35-44s runtime, passes scene visual cues into data/lines.json, masters
voice at -14 LUFS, and mixes with synthesized marimba/music-box + soft breeze
bed and scene SFX into audio/mix.m4a (48kHz stereo AAC).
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
import wave
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
DATA_DIR = ROOT_DIR / "data"
AUDIO_DIR = ROOT_DIR / "audio"
DEFAULT_SCRIPT_PATH = DATA_DIR / "script.json"
LINES_PATH = DATA_DIR / "lines.json"
MIX_PATH = AUDIO_DIR / "mix.m4a"

SAMPLE_RATE = 48000
EDGE_VOICES = [
    "en-US-AnaNeural",
    "en-US-AriaNeural",
    "en-GB-MaisieNeural",
]
BASE_EDGE_RATE = "-3%"
BASE_EDGE_PITCH = "+2Hz"

TARGET_MIN_DURATION = 35.0
TARGET_MAX_DURATION = 44.0


def log(msg: str) -> None:
    ts = dt.datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [voice] {msg}", flush=True)


def run_ffmpeg(args: list[str]) -> None:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg error ({' '.join(args[:6])}): {proc.stderr.strip()}")


def wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate()
        return frames / float(rate)


def prosody_for_scene(scene: dict[str, Any], is_last_scene: bool) -> tuple[str, str]:
    """Return subtle kids storytelling rate & pitch adjustments per scene emotion."""
    emotion = str(scene.get("emotion", "happy")).strip().lower()
    action = str(scene.get("action_preset", "")).strip().lower()

    if is_last_scene or emotion == "caring":
        return "-5%", "+1Hz"
    if action == "celebrate" or emotion == "happy":
        return "-1%", "+4Hz"
    if emotion == "surprised":
        return "+1%", "+5Hz"
    if emotion == "curious":
        return "-2%", "+3Hz"
    if emotion == "determined":
        return "-2%", "+2Hz"
    return BASE_EDGE_RATE, BASE_EDGE_PITCH


def build_proportional_word_timings(
    narration: str,
    total_dur: float,
) -> list[dict[str, Any]]:
    tokens = [t for t in narration.strip().split() if t]
    if not tokens:
        return []
    weights = [
        max(2.0, len(re.sub(r"[^A-Za-z0-9]", "", t)) + (1.2 if t[-1] in ".!?," else 0.0))
        for t in tokens
    ]
    weight_sum = sum(weights)
    usable_start = min(0.03, total_dur * 0.05)
    usable_dur = max(0.05, total_dur - usable_start - min(0.04, total_dur * 0.05))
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
    """Map raw TTS WordBoundary timestamps back to exact display tokens in narration."""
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
            aligned.append(
                {
                    "word": tok,
                    "start": round(start_t, 3),
                    "end": round(max(start_t + 0.04, end_t), 3),
                }
            )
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


def detect_speech_bounds(wav_path: Path, threshold: int = 220) -> tuple[float, float]:
    """Scan 16-bit mono PCM WAV to find exact speech start and end times."""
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

    trim_start = max(0.0, (first_idx / float(rate)) - 0.030)
    trim_end = min(total_dur, (last_idx / float(rate)) + 0.055)
    if trim_end - trim_start < 0.25:
        return 0.0, total_dur
    return trim_start, trim_end


def trim_scene_audio(
    src_audio: Path,
    dest_wav: Path,
    raw_boundaries: list[dict[str, Any]],
    narration: str,
) -> tuple[float, list[dict[str, Any]]]:
    """Decode to 48kHz mono WAV, trim dead air cleanly, and shift WordBoundary timings."""
    decoded = dest_wav.with_suffix(".decoded.wav")
    run_ffmpeg(["-i", str(src_audio), "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(decoded)])

    trim_start, trim_end = detect_speech_bounds(decoded)
    trimmed_dur_est = max(0.25, trim_end - trim_start)
    fade_out_start = max(0.0, trimmed_dur_est - 0.014)

    run_ffmpeg(
        [
            "-i",
            str(decoded),
            "-af",
            (
                f"atrim=start={trim_start:.4f}:end={trim_end:.4f},"
                "asetpts=PTS-STARTPTS,"
                f"afade=t=in:st=0:d=0.010,afade=t=out:st={fade_out_start:.4f}:d=0.014"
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


async def synthesize_edge_scene(
    text: str,
    voice: str,
    out_mp3: Path,
    rate: str = BASE_EDGE_RATE,
    pitch: str = BASE_EDGE_PITCH,
) -> list[dict[str, Any]]:
    import edge_tts

    sig = inspect.signature(edge_tts.Communicate.__init__).parameters
    kwargs: dict[str, Any] = {
        "rate": rate,
        "pitch": pitch,
    }
    if "boundary" in sig:
        kwargs["boundary"] = "WordBoundary"
    if "connect_timeout" in sig:
        kwargs["connect_timeout"] = 10
    if "receive_timeout" in sig:
        kwargs["receive_timeout"] = 30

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
                boundaries.append(
                    {
                        "text": chunk.get("text", ""),
                        "start": start,
                        "end": start + max(0.04, dur),
                    }
                )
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


def synthesize_ffmpeg_synthetic_scene(
    text: str,
    out_wav: Path,
    seed: int = 0,
) -> list[dict[str, Any]]:
    """Generate pleasant formant-like speech cadence via FFmpeg synthetic tone + word boundaries."""
    tokens = [t for t in text.strip().split() if t]
    if not tokens:
        tokens = ["story"]

    rng = random.Random(seed + sum(ord(c) for c in text))
    word_durs: list[float] = []
    for tok in tokens:
        syllable_est = max(1, len(re.sub(r"[^aeiouyAEIOUY]", "", tok)))
        dur = min(0.55, max(0.24, 0.22 + syllable_est * 0.085 + rng.uniform(-0.02, 0.03)))
        if tok[-1] in ".!?":
            dur += 0.09
        word_durs.append(dur)

    gap = 0.045
    total_dur = sum(word_durs) + gap * max(0, len(tokens) - 1) + 0.04

    boundaries: list[dict[str, Any]] = []
    env_terms: list[str] = []
    cursor = 0.02
    for idx, (tok, dur) in enumerate(zip(tokens, word_durs)):
        s = cursor
        e = cursor + dur
        boundaries.append({"text": tok, "start": s, "end": e})
        mid = (s + e) * 0.5
        half = max(0.05, dur * 0.5)
        freq = 255 + (idx % 5) * 22 + rng.randint(-8, 10)
        term = (
            f"between(t,{s:.3f},{e:.3f})*"
            f"(1-pow((t-{mid:.3f})/{half:.3f},2))*"
            f"(0.55*sin(2*PI*{freq}*t)+0.30*sin(2*PI*{freq*2}*t)+0.15*sin(2*PI*{freq*3}*t))"
        )
        env_terms.append(term)
        cursor = e + gap

    expr = "0.28*(" + "+".join(env_terms) + ")"
    run_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            f"aevalsrc='{expr}':s={SAMPLE_RATE}:d={total_dur:.3f}",
            "-af",
            "lowpass=f=1800,highpass=f=140",
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            "-c:a",
            "pcm_s16le",
            str(out_wav),
        ]
    )
    return boundaries


def apply_atempo_scene(
    wav_path: Path,
    tempo: float,
    words: list[dict[str, Any]],
) -> tuple[float, list[dict[str, Any]]]:
    if abs(tempo - 1.0) < 0.005:
        return wav_duration(wav_path), words
    tmp = wav_path.with_suffix(".tempo.wav")
    run_ffmpeg(
        [
            "-i",
            str(wav_path),
            "-af",
            f"atempo={tempo:.5f}",
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            "-c:a",
            "pcm_s16le",
            str(tmp),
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


def synthesize_background_bed(
    out_wav: Path,
    total_duration: float,
    palette: str,
) -> None:
    """Synthesize a gentle stereo marimba/music-box + soft breeze bed (48kHz)."""
    n_frames = int(round(total_duration * SAMPLE_RATE))

    palettes_notes = {
        "sunny_meadow": [523.25, 659.25, 783.99, 880.00, 1046.50, 880.00, 783.99, 659.25],
        "starry_night": [392.00, 493.88, 587.33, 783.99, 659.25, 587.33, 493.88, 440.00],
        "cozy_cottage": [440.00, 554.37, 659.25, 880.00, 739.99, 659.25, 554.37, 493.88],
        "magic_woods": [493.88, 587.33, 739.99, 880.00, 987.77, 880.00, 739.99, 587.33],
    }
    notes = palettes_notes.get(palette, palettes_notes["sunny_meadow"])
    bass_notes = [n * 0.25 for n in notes[:4]]

    step_sec = 0.50
    step_samples = int(step_sec * SAMPLE_RATE)

    left = [0.0] * n_frames
    right = [0.0] * n_frames

    num_steps = int(math.ceil(total_duration / step_sec))
    for s_idx in range(num_steps):
        start_sample = s_idx * step_samples
        if start_sample >= n_frames:
            break
        freq = notes[s_idx % len(notes)]
        bass_freq = bass_notes[(s_idx // 4) % len(bass_notes)] if s_idx % 4 == 0 else 0.0
        pan = 0.5 + 0.18 * math.sin(s_idx * 0.7)
        l_gain = math.sqrt(1.0 - pan)
        r_gain = math.sqrt(pan)

        note_len = min(n_frames - start_sample, int(0.85 * SAMPLE_RATE))
        two_pi_f = 2.0 * math.pi * freq / SAMPLE_RATE
        two_pi_f2 = 2.0 * math.pi * (freq * 2.0) / SAMPLE_RATE
        two_pi_bass = 2.0 * math.pi * bass_freq / SAMPLE_RATE

        for k in range(note_len):
            t_k = k / float(SAMPLE_RATE)
            attack = min(1.0, k / (0.006 * SAMPLE_RATE))
            env = attack * math.exp(-t_k * 5.2)
            sample = env * (0.20 * math.sin(two_pi_f * k) + 0.06 * math.sin(two_pi_f2 * k))
            if bass_freq > 0.0:
                bass_env = attack * math.exp(-t_k * 2.0)
                sample += bass_env * 0.14 * math.sin(two_pi_bass * k)
            idx = start_sample + k
            left[idx] += sample * l_gain
            right[idx] += sample * r_gain

    rng = random.Random(2026)
    lp_l = 0.0
    lp_r = 0.0
    fade_in_samples = int(1.0 * SAMPLE_RATE)
    fade_out_samples = int(1.2 * SAMPLE_RATE)
    for i in range(n_frames):
        wn_l = rng.uniform(-1.0, 1.0)
        wn_r = rng.uniform(-1.0, 1.0)
        lp_l = lp_l * 0.985 + wn_l * 0.015
        lp_r = lp_r * 0.985 + wn_r * 0.015
        sway = 0.7 + 0.3 * math.sin(2.0 * math.pi * 0.14 * (i / float(SAMPLE_RATE)))
        breeze_l = lp_l * 0.16 * sway
        breeze_r = lp_r * 0.16 * sway

        env_global = 1.0
        if i < fade_in_samples:
            env_global = i / float(fade_in_samples)
        elif i > n_frames - fade_out_samples:
            env_global = max(0.0, (n_frames - i) / float(fade_out_samples))

        left[i] = max(-0.95, min(0.95, (left[i] + breeze_l) * env_global))
        right[i] = max(-0.95, min(0.95, (right[i] + breeze_r) * env_global))

    pcm = bytearray(n_frames * 4)
    for i in range(n_frames):
        li = int(left[i] * 32767.0)
        ri = int(right[i] * 32767.0)
        struct.pack_into("<hh", pcm, i * 4, li, ri)

    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(bytes(pcm))


def synthesize_sfx_track(
    out_wav: Path,
    total_duration: float,
    lines: list[dict[str, Any]],
) -> None:
    """Synthesize gentle chime, twinkle, boing, and pop cues synced to scene starts."""
    n_frames = int(round(total_duration * SAMPLE_RATE))
    left = [0.0] * n_frames
    right = [0.0] * n_frames

    def add_tone(
        start_sec: float,
        freq: float,
        dur_sec: float,
        amp: float,
        pan: float = 0.5,
        sweep_to: float | None = None,
    ) -> None:
        s_idx = max(0, int(start_sec * SAMPLE_RATE))
        length = min(n_frames - s_idx, int(dur_sec * SAMPLE_RATE))
        if length <= 0:
            return
        l_g = math.sqrt(1.0 - pan)
        r_g = math.sqrt(pan)
        phase = 0.0
        for k in range(length):
            t_k = k / float(SAMPLE_RATE)
            frac = k / float(max(1, length))
            f_inst = freq if sweep_to is None else (freq + (sweep_to - freq) * frac)
            phase += 2.0 * math.pi * f_inst / SAMPLE_RATE
            att = min(1.0, k / (0.005 * SAMPLE_RATE))
            env = att * math.exp(-t_k * (4.5 / max(0.25, dur_sec)))
            val = amp * env * (math.sin(phase) + 0.25 * math.sin(2.0 * phase))
            left[s_idx + k] += val * l_g
            right[s_idx + k] += val * r_g

    for idx, line in enumerate(lines):
        cue = str(line.get("sfx_cue", "")).strip().upper()
        t0 = float(line["start"]) + 0.04
        if cue == "CHIME!":
            add_tone(t0, 1046.50, 0.72, 0.21, pan=0.45)
            add_tone(t0 + 0.08, 1318.51, 0.78, 0.19, pan=0.55)
            add_tone(t0 + 0.16, 1567.98, 0.88, 0.17, pan=0.50)
        elif cue == "TWINKLE!":
            for n_i, f in enumerate((1318.5, 1568.0, 1760.0, 2093.0)):
                add_tone(t0 + n_i * 0.065, f, 0.46, 0.15, pan=0.35 + n_i * 0.1)
        elif cue == "BOING!":
            add_tone(t0, 280.0, 0.35, 0.25, pan=0.50, sweep_to=640.0)
        elif cue == "POP!":
            add_tone(t0, 540.0, 0.13, 0.25, pan=0.48, sweep_to=940.0)
            add_tone(t0 + 0.05, 1174.66, 0.22, 0.13, pan=0.55)
        elif idx == len(lines) - 1:
            add_tone(t0, 1046.50, 0.68, 0.15, pan=0.45)
            add_tone(t0 + 0.10, 1567.98, 0.78, 0.13, pan=0.55)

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
    """Synthesize each scene with Edge-TTS chain -> gTTS -> FFmpeg synthetic fallback."""
    scene_wavs: list[Path] = []
    scene_words: list[list[dict[str, Any]]] = []

    backends: list[tuple[str, str]] = []
    if not force_synthetic:
        for v in EDGE_VOICES:
            backends.append(("edge", v))
        backends.append(("gtts", "gTTS-en"))
    backends.append(("synthetic", "ffmpeg-synthetic"))

    chosen_backend: tuple[str, str] | None = None
    voice_used_label = "ffmpeg-synthetic"

    for idx, scene in enumerate(scenes):
        narration = scene["narration"]
        trimmed_wav = work_dir / f"scene_{idx:02d}.wav"

        raw_mp3 = work_dir / f"scene_{idx:02d}_raw.mp3"
        raw_wav = work_dir / f"scene_{idx:02d}_raw.wav"
        raw_bounds: list[dict[str, Any]] = []
        src_path: Path | None = None
        rate_str, pitch_str = prosody_for_scene(scene, is_last_scene=(idx == len(scenes) - 1))

        candidate_order = (
            [chosen_backend] + [b for b in backends if b != chosen_backend]
            if chosen_backend is not None
            else backends
        )

        for kind, name in candidate_order:
            succeeded = False
            for attempt in range(2):
                try:
                    if kind == "edge":
                        raw_bounds = asyncio.run(
                            synthesize_edge_scene(narration, name, raw_mp3, rate=rate_str, pitch=pitch_str)
                        )
                        src_path = raw_mp3
                    elif kind == "gtts":
                        raw_bounds = synthesize_gtts_scene(narration, raw_mp3)
                        src_path = raw_mp3
                    else:
                        raw_bounds = synthesize_ffmpeg_synthetic_scene(narration, raw_wav, seed=idx * 31)
                        src_path = raw_wav

                    chosen_backend = (kind, name)
                    voice_used_label = name
                    succeeded = True
                    break
                except Exception as exc:
                    if attempt == 0 and kind in ("edge", "gtts"):
                        continue
                    log(f"Scene {idx} TTS backend ({kind}:{name}) failed ({exc}); trying fallback.")
            if succeeded:
                break

        if src_path is None:
            raise RuntimeError(f"All TTS backends failed for scene {idx}.")

        dur, words = trim_scene_audio(src_path, trimmed_wav, raw_bounds, narration)
        scene_wavs.append(trimmed_wav)
        scene_words.append(words)
        log(f"Scene {idx} ({voice_used_label}): {dur:.2f}s, {len(words)} words")

    return scene_wavs, scene_words, voice_used_label


def fit_timeline_and_build_voice(
    scenes: list[dict[str, Any]],
    scene_wavs: list[Path],
    scene_words: list[list[dict[str, Any]]],
    work_dir: Path,
) -> tuple[Path, list[dict[str, Any]], float]:
    """Fit total duration into ~35-44s and concatenate scene WAVs + gaps cleanly."""
    durs = [wav_duration(p) for p in scene_wavs]
    n = len(scenes)
    intro_pad = 0.42
    outro_pad = 0.95
    gaps = [0.52 if i in (n - 2, 2) else 0.36 for i in range(max(0, n - 1))]

    total = intro_pad + sum(durs) + sum(gaps) + outro_pad
    log(f"Initial timeline duration: {total:.2f}s (speech={sum(durs):.2f}s)")

    if total < TARGET_MIN_DURATION:
        intro_pad = 0.55
        outro_pad = 1.45
        gaps = [0.66 if i in (n - 2, 2) else 0.52 for i in range(max(0, n - 1))]
        total = intro_pad + sum(durs) + sum(gaps) + outro_pad

        if total < TARGET_MIN_DURATION:
            target_speech = 37.2 - intro_pad - sum(gaps) - outro_pad
            tempo = max(0.84, sum(durs) / max(1.0, target_speech))
            if tempo < 0.995:
                log(f"Applying gentle atempo={tempo:.3f} to warm up pacing into 35-44s.")
                for i in range(n):
                    durs[i], scene_words[i] = apply_atempo_scene(scene_wavs[i], tempo, scene_words[i])
            total = intro_pad + sum(durs) + sum(gaps) + outro_pad
            if total < TARGET_MIN_DURATION:
                outro_pad += (TARGET_MIN_DURATION + 0.6) - total

    elif total > TARGET_MAX_DURATION:
        intro_pad = 0.25
        outro_pad = 0.60
        gaps = [0.28 if i == n - 2 else 0.18 for i in range(max(0, n - 1))]
        total = intro_pad + sum(durs) + sum(gaps) + outro_pad

        if total > TARGET_MAX_DURATION:
            target_speech = 41.8 - intro_pad - sum(gaps) - outro_pad
            tempo = min(1.22, sum(durs) / max(1.0, target_speech))
            if tempo > 1.005:
                log(f"Applying gentle atempo={tempo:.3f} to fit within 35-44s.")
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
                "narration": scene["narration"],
                "character_key": scene["character_key"],
                "secondary_character": scene.get("secondary_character", "none"),
                "emotion": scene["emotion"],
                "action_preset": scene["action_preset"],
                "bg_setting": scene["bg_setting"],
                "prop_cue": scene.get("prop_cue", "none"),
                "camera_motion": scene.get("camera_motion", "gentle_drift"),
                "mood_tone": scene.get("mood_tone", "playful"),
                "caption_badge": scene["caption_badge"],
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
    concat_lines = [f"file '{p.resolve().as_posix()}'" for p in concat_entries]
    concat_list_path.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

    voice_raw_wav = work_dir / "voice_raw.wav"
    run_ffmpeg(
        [
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list_path),
            "-ac",
            "2",
            "-ar",
            str(SAMPLE_RATE),
            "-c:a",
            "pcm_s16le",
            str(voice_raw_wav),
        ]
    )
    log(f"Final timeline duration: {total_duration:.3f}s")
    return voice_raw_wav, lines, total_duration


def master_and_mix_audio(
    voice_raw_wav: Path,
    total_duration: float,
    palette: str,
    lines: list[dict[str, Any]],
    work_dir: Path,
    out_m4a: Path,
) -> None:
    """Master voice (-14 LUFS) and mix ducked music bed + chime SFX into 48kHz stereo AAC."""
    voice_master_wav = work_dir / "voice_master.wav"
    music_bed_wav = work_dir / "music_bed.wav"
    sfx_wav = work_dir / "sfx.wav"

    run_ffmpeg(
        [
            "-i",
            str(voice_raw_wav),
            "-af",
            (
                "highpass=f=85,"
                "equalizer=f=240:t=q:w=1.2:g=1.4,"
                "equalizer=f=3200:t=q:w=1.5:g=1.8,"
                "acompressor=threshold=-20dB:ratio=2.5:attack=12:release=140:makeup=2dB,"
                "loudnorm=I=-14:TP=-1.5:LRA=8"
            ),
            "-ac",
            "2",
            "-ar",
            str(SAMPLE_RATE),
            "-c:a",
            "pcm_s16le",
            str(voice_master_wav),
        ]
    )

    synthesize_background_bed(music_bed_wav, total_duration, palette)
    synthesize_sfx_track(sfx_wav, total_duration, lines)

    filter_complex = (
        "[0:a]asplit=2[v_sc][v_mix];"
        "[1:a][v_sc]sidechaincompress=threshold=0.018:ratio=4.5:attack=30:release=320,"
        "volume=0.28[bed_ducked];"
        "[2:a]volume=0.42[sfx_lvl];"
        "[v_mix][bed_ducked][sfx_lvl]amix=inputs=3:duration=first:normalize=0,"
        "alimiter=limit=0.93[out]"
    )

    run_ffmpeg(
        [
            "-i",
            str(voice_master_wav),
            "-i",
            str(music_bed_wav),
            "-i",
            str(sfx_wav),
            "-filter_complex",
            filter_complex,
            "-map",
            "[out]",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            "2",
            str(out_m4a),
        ]
    )
    log(f"Mastered and mixed audio to {out_m4a}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="WonderTale Kids voice & audio pipeline")
    parser.add_argument("--script", type=Path, default=DEFAULT_SCRIPT_PATH, help="Path to data/script.json")
    parser.add_argument("--fps", type=int, default=24, help="Target video FPS (default 24)")
    parser.add_argument("--synthetic", action="store_true", help="Force FFmpeg synthetic speech fallback")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not args.script.is_file():
        raise FileNotFoundError(f"Script file not found: {args.script}")

    script = json.loads(args.script.read_text(encoding="utf-8"))
    scenes = script.get("scenes", [])
    if not scenes:
        raise ValueError("Script JSON contains no scenes.")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="wondertale_voice_") as tmp_dir:
        work_dir = Path(tmp_dir)
        scene_wavs, scene_words, voice_used = synthesize_all_scenes(
            scenes,
            work_dir,
            force_synthetic=bool(args.synthetic),
        )
        voice_raw_wav, lines, total_duration = fit_timeline_and_build_voice(
            scenes,
            scene_wavs,
            scene_words,
            work_dir,
        )
        master_and_mix_audio(
            voice_raw_wav,
            total_duration,
            script.get("theme_palette", "sunny_meadow"),
            lines,
            work_dir,
            MIX_PATH,
        )

    lines_payload = {
        "fps": int(args.fps),
        "total_duration": total_duration,
        "voice_used": voice_used,
        "title": script.get("title", ""),
        "moral": script.get("moral", ""),
        "theme_palette": script.get("theme_palette", "sunny_meadow"),
        "lines": lines,
    }
    LINES_PATH.write_text(json.dumps(lines_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log(f"Wrote {LINES_PATH} (total_duration={total_duration:.3f}s, scenes={len(lines)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
