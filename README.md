# WonderTale Kids — Automated YouTube Shorts Pipeline

Production-grade, 100% automated cloud YouTube Shorts pipeline for **WonderTale Kids** (`@WonderTaleKidsShorts`), producing animated 9:16 children's moral stories using **GitHub Actions + Google Sheets + Gemini (`google-genai`) + Edge-TTS + Puppeteer HTML5 Canvas + FFmpeg + YouTube Data API v3**.

## Architecture

1. **[orchestrate.py](orchestrate.py)**:
   - Reads the next pending row (or `--sr-no`) from the Google Sheet tab `Stories Queue` (`Sr. No.`, `Series`, `Title`, `Moral`, `Characters`, `Setting`, `Status`, `Notes`, `YouTube_ID`, `YouTube_URL`, `Published_At`).
   - Enforces `MAX_SHORTS_PER_DAY` (default `2`) for automated scheduled runs.
   - Generates a child-safe, 7–9 scene (~85–115 word) story JSON via `gemini-2.5-flash` (with `gemini-2.5-flash-lite` and deterministic fallback).
   - Executes `voice.py` and `render.mjs`, validates `output/short.mp4` (`1080x1920`, H.264/AAC) and `output/thumbnail.jpg`.
   - Verifies `EXPECTED_CHANNEL_NAME` (`"WonderTale Kids"`) before uploading video (`categoryId: "1"`, `selfDeclaredMadeForKids: True`), custom thumbnail, and inserting into `"<Series> — Kids Moral Stories"` playlist.
   - Updates Google Sheet (`Status = "Published"`, `YouTube_ID`, `YouTube_URL`, `Published_At`) and appends to `published.json`.
2. **[voice.py](voice.py)**:
   - Synthesizes narration with `edge-tts` (`en-US-AnaNeural` primary, `en-US-AriaNeural` & `en-GB-MaisieNeural` fallbacks, `gTTS`, and FFmpeg synthetic fallback) at rate `-3%` and pitch `+1Hz`.
   - Extracts & aligns `WordBoundary` timings, trims dead air, fits duration into ~35–44s, masters voice (`highpass`, compression, `-14 LUFS` `loudnorm`), and mixes a synthesized marimba/music-box + soft breeze bed with sidechain ducking and scene chime cues into `audio/mix.m4a` and `data/lines.json`.
3. **[compositor.html](compositor.html)**:
   - `1080x1920` HTML5 Canvas storybook engine with 4 parallax backgrounds (`sunny_meadow`, `starry_night`, `cozy_cottage`, `magic_woods`), 5 expressive illustrated characters (`fox_cub`, `little_bear`, `wise_owl`, `sunny_bunny`, `star_buddy`) with blinking, word-synced mouth animation, emotions, and `action_preset` motion, plus top countdown header, caption badges, SFX pops, moral banner, and word-highlighted captions.
4. **[render.mjs](render.mjs)**:
   - Multi-worker `puppeteer-core` renderer piping JPEG frames directly into FFmpeg (`libx264`, `24` fps, `yuv420p`, `-crf 20`, `-preset veryfast`, `-movflags +faststart`) muxed with `audio/mix.m4a`.
5. **[scripts/get_youtube_token.py](scripts/get_youtube_token.py)** & **[.github/workflows/daily-kids-shorts.yml](.github/workflows/daily-kids-shorts.yml)**:
   - OAuth2 token generator (`youtube.upload`, `youtube`) and daily GitHub Actions runner with `workflow_dispatch` inputs (`sr_no`, `dry_run`, `privacy_status`).

## GitHub Actions Setup

### Secrets
- `GOOGLE_SERVICE_ACCOUNT_JSON`: Service account JSON key with Editor access to your Google Sheet.
- `SHORTS_SHEET_ID`: Spreadsheet ID containing the episode queue.
- `GEMINI_API_KEY`: Google AI Studio Gemini API key.
- `YOUTUBE_CLIENT_ID`: OAuth2 Desktop client ID.
- `YOUTUBE_CLIENT_SECRET`: OAuth2 Desktop client secret.
- `YOUTUBE_REFRESH_TOKEN`: Generated via `python scripts/get_youtube_token.py --client-secrets client_secret.json`.

### Optional Repository Variables
- `EXPECTED_CHANNEL_NAME`: Defaults to `WonderTale Kids`.
- `SHORTS_SHEET_TAB`: Optional tab name override (defaults to `Stories Queue`, falling back to the first tab).

## Local Usage & Smoke Testing

```bash
pip install -r requirements.txt
npm install

# 100% offline end-to-end smoke test (no network or API keys required)
python orchestrate.py --offline-smoke

# Synthetic story with live Edge-TTS test (no Sheet/Gemini/YouTube needed)
python orchestrate.py --synthetic --dry-run

# Real Sheet + Gemini dry run
python orchestrate.py --sr-no 1 --dry-run
```
