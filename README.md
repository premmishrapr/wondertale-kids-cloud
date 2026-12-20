# Zero Margin — Automated Extreme Survival YouTube Pipeline

Automated US adult YouTube Shorts & Case Files pipeline for **Zero Margin**, producing dark, hyper-realistic 9:16 Extreme Survival & Real Disaster Shorts (22–28s, 55–70 words) and 16:9 long-form case files using **GitHub Actions + Google Sheets + Gemini (`google-genai`) + Edge-TTS + Pollinations/HF/Cloudflare Flux + Puppeteer HTML5 Canvas + FFmpeg + YouTube Data API v3**.

## Architecture

1. **[orchestrate.py](orchestrate.py)**:
   - Reads pending rows from Google Sheets (`SPREADSHEET_ID` / `GOOGLE_SHEET_ID` / `SHORTS_SHEET_ID`) using columns `Sr No`, `Topic`, `Angle / Hook`, `Category`, `Status`, `Video URL`, `Upload Date`.
   - Auto-replenishes fresh non-duplicate Extreme Survival topics via Gemini if no pending rows remain.
   - Generates 22–28s (55–70 word) high-retention scripts with a brutal 0–2s mid-crisis hook, zero outro/CTA, and a reach-safety filter blocking YouTube-suppressed graphic words.
   - Uploads with `selfDeclaredMadeForKids: False`, `categoryId: "27"` (Education), `en-US`, and `#survival #truestory #cavediving #deepsea #shorts`.
2. **[voice.py](voice.py)**:
   - Deep US male narrator (`en-US-AndrewNeural` -> `en-US-ChristopherNeural` -> `en-US-GuyNeural` -> `en-US-EricNeural` -> `gTTS`), starting immediately at `0.05s` with dark ambient sub-drone + Frame-1 tension hit and `volumedetect` validation.
3. **[scripts/generate_storybook_shots.py](scripts/generate_storybook_shots.py)**:
   - Dark, claustrophobic, hyper-realistic 9:16/16:9 survival documentary frames via Pollinations (`model=flux`), Hugging Face (`FLUX.1-schnell`), and Cloudflare Workers AI fallback.
4. **[compositor.html](compositor.html)** & **[long_compositor.html](long_compositor.html)**:
   - Frame-1 instant visual with 2–3 word hook headline flash, 2.5–3.5s Ken Burns cuts, subtle `ZERO MARGIN` badge, and mobile-first safe-zone captions.
5. **[render.mjs](render.mjs)**:
   - Multi-worker `puppeteer-core` renderer piping MJPEG frames into FFmpeg (`libx264`, `yuv420p`, `aac`) muxed with `audio/mix.m4a`.

## GitHub Actions Schedules (US Peak Hours)
- **Shorts (`daily-kids-shorts.yml`)**: `0 19 * * *` (12:30 AM IST) & `0 22 * * *` (3:30 AM IST)
- **Long Case Files (`weekly-kids-long.yml`)**: `0 21 * * 3,6`
