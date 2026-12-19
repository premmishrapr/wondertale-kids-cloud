#!/usr/bin/env node
/**
 * WonderTale Kids — Multi-worker Puppeteer + FFmpeg 9:16 Renderer (render.mjs).
 *
 * Auto-detects Chrome/Chromium/Edge across Linux, Windows, and macOS, drives
 * compositor.html across parallel Puppeteer worker pages, saves output/thumbnail.jpg,
 * and pipes raw JPEG frames into FFmpeg muxed with audio/mix.m4a -> output/short.mp4.
 */

import { execSync, spawn } from "node:child_process";
import { once } from "node:events";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import puppeteer from "puppeteer-core";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const DATA_DIR = path.join(__dirname, "data");
const AUDIO_DIR = path.join(__dirname, "audio");
const OUTPUT_DIR = path.join(__dirname, "output");

const LINES_PATH = path.join(DATA_DIR, "lines.json");
const SCRIPT_PATH = path.join(DATA_DIR, "script.json");
const MANIFEST_PATH = path.join(DATA_DIR, "assets_manifest.json");
const SHOTS_DIR = path.join(__dirname, "cache", "episode_shots");
const MIX_PATH = path.join(AUDIO_DIR, "mix.m4a");
const COMPOSITOR_PATH = path.join(__dirname, "compositor.html");
const VIDEO_OUT = path.join(OUTPUT_DIR, "short.mp4");
const THUMB_OUT = path.join(OUTPUT_DIR, "thumbnail.jpg");

function fileToDataUrl(filePath) {
  if (!filePath || !fs.existsSync(filePath)) return null;
  const ext = path.extname(filePath).toLowerCase();
  let mime = "image/jpeg";
  if (ext === ".png") mime = "image/png";
  else if (ext === ".webp") mime = "image/webp";
  const b64 = fs.readFileSync(filePath).toString("base64");
  return `data:${mime};base64,${b64}`;
}

function loadStorybookImagesPayload(sceneCount, manifestPath = MANIFEST_PATH) {
  const payload = {
    cover: null,
    shotScenes: [],
    shot_scenes: [],
  };

  if (fs.existsSync(manifestPath)) {
    const manifest = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
    payload.cover = fileToDataUrl(manifest.cover_path);
    if (Array.isArray(manifest.shot_scenes)) {
      payload.shotScenes = manifest.shot_scenes.map((sc) => ({
        shot_index: Number(sc.shot_index ?? sc.sceneIndex ?? 0),
        character_key: sc.character_key || "",
        dataUrl: fileToDataUrl(sc.image_path),
      }));
      payload.shot_scenes = payload.shotScenes.map((sc) => sc.dataUrl || null);
    }
  } else if (fs.existsSync(SHOTS_DIR)) {
    const count = Math.max(1, sceneCount || 8);
    for (let i = 0; i < count; i++) {
      const p = path.join(SHOTS_DIR, `shot_${i}.jpg`);
      if (fs.existsSync(p)) {
        const dataUrl = fileToDataUrl(p);
        payload.shotScenes.push({ shot_index: i, character_key: "", dataUrl });
        payload.shot_scenes.push(dataUrl);
      }
    }
  }

  if (!payload.cover && payload.shot_scenes[0]) {
    payload.cover = payload.shot_scenes[0];
  }
  return payload;
}

function log(msg) {
  const ts = new Date().toTimeString().slice(0, 8);
  console.log(`[${ts}] [render] ${msg}`);
}

function parseCliArgs(argv) {
  const args = {
    workers: null,
    quality: 0.88,
    width: 1080,
    height: 1920,
    compositor: COMPOSITOR_PATH,
    script: SCRIPT_PATH,
    lines: LINES_PATH,
    audio: MIX_PATH,
    manifest: MANIFEST_PATH,
    outVideo: VIDEO_OUT,
    outThumb: THUMB_OUT,
  };
  for (let i = 2; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--workers" && argv[i + 1]) args.workers = Number(argv[++i]);
    else if (a === "--quality" && argv[i + 1]) args.quality = Number(argv[++i]);
    else if (a === "--width" && argv[i + 1]) args.width = Math.max(640, Number(argv[++i]) || 1080);
    else if (a === "--height" && argv[i + 1]) args.height = Math.max(480, Number(argv[++i]) || 1920);
    else if (a === "--compositor" && argv[i + 1]) args.compositor = path.resolve(__dirname, argv[++i]);
    else if (a === "--script" && argv[i + 1]) args.script = path.resolve(__dirname, argv[++i]);
    else if (a === "--lines" && argv[i + 1]) args.lines = path.resolve(__dirname, argv[++i]);
    else if (a === "--audio" && argv[i + 1]) args.audio = path.resolve(__dirname, argv[++i]);
    else if (a === "--manifest" && argv[i + 1]) args.manifest = path.resolve(__dirname, argv[++i]);
    else if (a === "--out-video" && argv[i + 1]) args.outVideo = path.resolve(__dirname, argv[++i]);
    else if (a === "--out-thumb" && argv[i + 1]) args.outThumb = path.resolve(__dirname, argv[++i]);
  }
  return args;
}

function detectChromeExecutable() {
  const envCandidates = [
    process.env.PUPPETEER_EXECUTABLE_PATH,
    process.env.CHROME_PATH,
    process.env.CHROMIUM_PATH,
  ].filter(Boolean);

  for (const p of envCandidates) {
    if (fs.existsSync(p)) return p;
  }

  const platform = process.platform;
  const candidates = [];

  if (platform === "win32") {
    const localAppData = process.env.LOCALAPPDATA || "";
    const progFiles = process.env.PROGRAMFILES || "C:\\Program Files";
    const progFiles86 = process.env["PROGRAMFILES(X86)"] || "C:\\Program Files (x86)";
    candidates.push(
      path.join(progFiles, "Google\\Chrome\\Application\\chrome.exe"),
      path.join(progFiles86, "Google\\Chrome\\Application\\chrome.exe"),
      path.join(localAppData, "Google\\Chrome\\Application\\chrome.exe"),
      path.join(progFiles86, "Microsoft\\Edge\\Application\\msedge.exe"),
      path.join(progFiles, "Microsoft\\Edge\\Application\\msedge.exe"),
      path.join(progFiles, "Chromium\\Application\\chrome.exe")
    );
  } else if (platform === "darwin") {
    candidates.push(
      "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
      "/Applications/Chromium.app/Contents/MacOS/Chromium",
      "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
      "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary"
    );
  } else {
    candidates.push(
      "/usr/bin/google-chrome",
      "/usr/bin/google-chrome-stable",
      "/usr/bin/chromium",
      "/usr/bin/chromium-browser",
      "/snap/bin/chromium",
      "/usr/bin/microsoft-edge"
    );
  }

  for (const p of candidates) {
    if (p && fs.existsSync(p)) return p;
  }

  const lookupCmds =
    platform === "win32"
      ? ["where chrome", "where msedge"]
      : ["which google-chrome", "which chromium", "which chromium-browser", "which microsoft-edge"];

  for (const cmd of lookupCmds) {
    try {
      const out = execSync(cmd, { encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] })
        .split(/\r?\n/)
        .map((s) => s.trim())
        .find((s) => s && fs.existsSync(s));
      if (out) return out;
    } catch {
      // Ignore missing binary lookup failures.
    }
  }

  throw new Error(
    "Could not locate Chrome/Chromium/Edge. Set PUPPETEER_EXECUTABLE_PATH or CHROME_PATH."
  );
}

function decodeDataUrlToBuffer(dataUrl) {
  if (typeof dataUrl !== "string" || !dataUrl.length) {
    throw new Error("Empty frame data URL returned by compositor.");
  }
  const commaIdx = dataUrl.indexOf(",");
  const b64 = commaIdx >= 0 ? dataUrl.slice(commaIdx + 1) : dataUrl;
  const buf = Buffer.from(b64, "base64");
  if (!buf.length) {
    throw new Error("Decoded frame buffer is empty.");
  }
  return buf;
}

async function createWorker(executablePath, compositorUrl, config, width = 1080, height = 1920) {
  const browser = await puppeteer.launch({
    executablePath,
    headless: true,
    args: [
      "--no-sandbox",
      "--disable-setuid-sandbox",
      "--disable-dev-shm-usage",
      "--disable-background-timer-throttling",
      "--disable-renderer-backgrounding",
      "--font-render-hinting=full",
      "--hide-scrollbars",
      "--mute-audio",
    ],
  });

  const page = await browser.newPage();
  page.on("pageerror", (err) => {
    console.error(`[render] Browser pageerror: ${err?.message || err}`);
  });
  page.on("console", (msg) => {
    if (msg.type() === "error") {
      console.error(`[render] Browser console.error: ${msg.text()}`);
    }
  });
  await page.setViewport({ width, height, deviceScaleFactor: 1 });
  await page.goto(compositorUrl, { waitUntil: "load" });
  await page.evaluate(async () => {
    if (document.fonts && document.fonts.ready) {
      await document.fonts.ready;
    }
  });
  const initRes = await page.evaluate(async (cfg) => await window.initCompositor(cfg), config);
  if (!initRes || !initRes.ok) {
    await browser.close();
    throw new Error("Compositor initialization failed.");
  }
  return { browser, page, initRes };
}

async function writeChunk(stream, buffer) {
  if (!stream.write(buffer)) {
    await once(stream, "drain");
  }
}

async function main() {
  const cli = parseCliArgs(process.argv);

  if (!fs.existsSync(cli.lines)) {
    throw new Error(`Missing lines timing file: ${cli.lines}`);
  }
  if (!fs.existsSync(cli.audio) || fs.statSync(cli.audio).size < 10240) {
    throw new Error(`Missing or empty mixed audio file: ${cli.audio}`);
  }
  if (!fs.existsSync(cli.compositor)) {
    throw new Error(`Missing compositor HTML: ${cli.compositor}`);
  }

  fs.mkdirSync(path.dirname(cli.outVideo), { recursive: true });
  fs.mkdirSync(path.dirname(cli.outThumb), { recursive: true });

  const linesData = JSON.parse(fs.readFileSync(cli.lines, "utf8"));
  const scriptData = fs.existsSync(cli.script)
    ? JSON.parse(fs.readFileSync(cli.script, "utf8"))
    : {};

  const fps = Number(process.env.RENDER_FPS || linesData.fps || 30);
  const totalDuration = Number(linesData.total_duration || 36);
  const totalFrames = Math.max(1, Math.round(totalDuration * fps));
  const jpegQuality = Math.min(1.0, Math.max(0.5, cli.quality || 0.88));

  const cpuCount = os.cpus()?.length || 2;
  const envWorkers = Number(process.env.WORKERS || process.env.RENDER_WORKERS || 0);
  const requestedWorkers = cli.workers || envWorkers || (cpuCount >= 4 ? 3 : 2);
  const numWorkers = Math.max(1, Math.min(4, requestedWorkers));

  const sceneCount = (linesData.lines || scriptData.scenes || []).length;
  const imagesPayload = loadStorybookImagesPayload(sceneCount, cli.manifest);
  if (!imagesPayload.shot_scenes.some(Boolean)) {
    throw new Error(
      `No 3D storybook shot images found in ${cli.manifest} or ${SHOTS_DIR}. Run scripts/generate_storybook_shots.py first.`
    );
  }

  const executablePath = detectChromeExecutable();
  const compositorUrl = pathToFileURL(cli.compositor).href;
  const config = {
    fps,
    totalDuration,
    title: scriptData.title || linesData.title || "WonderTale Kids",
    moral: scriptData.moral || linesData.moral || "",
    thumbnail_hook: scriptData.thumbnail_hook || "",
    theme_palette: scriptData.theme_palette || linesData.theme_palette || "sunny_meadow",
    lines: linesData,
    script: scriptData,
    images: imagesPayload,
  };

  log(
    `Launching ${numWorkers} Puppeteer worker(s) using ${executablePath} (${totalFrames} frames @ ${fps}fps, ${cli.width}x${cli.height}, ${totalDuration.toFixed(2)}s, ${imagesPayload.shot_scenes.filter(Boolean).length} shots loaded)`
  );

  const workers = [];
  let ffmpegProc = null;
  const tStart = Date.now();

  try {
    const launched = await Promise.all(
      Array.from({ length: numWorkers }, () => createWorker(executablePath, compositorUrl, config, cli.width, cli.height))
    );
    workers.push(...launched);

    // Render cover thumbnail from primary worker
    const coverDataUrl = await workers[0].page.evaluate(() => window.renderCoverToJpeg(0.92));
    const coverBuf = decodeDataUrlToBuffer(coverDataUrl);
    fs.writeFileSync(cli.outThumb, coverBuf);
    log(`Saved thumbnail: ${cli.outThumb} (${(coverBuf.length / 1024).toFixed(1)} KB)`);

    // Spawn FFmpeg video + audio muxer receiving MJPEG stream on stdin
    const ffmpegArgs = [
      "-y",
      "-hide_banner",
      "-loglevel",
      "error",
      "-f",
      "image2pipe",
      "-vcodec",
      "mjpeg",
      "-framerate",
      String(fps),
      "-i",
      "pipe:0",
      "-i",
      cli.audio,
      "-map",
      "0:v:0",
      "-map",
      "1:a:0",
      "-vf",
      "scale=in_range=full:out_range=tv,format=yuv420p",
      "-color_range",
      "tv",
      "-c:v",
      "libx264",
      "-pix_fmt",
      "yuv420p",
      "-crf",
      "20",
      "-preset",
      "veryfast",
      "-movflags",
      "+faststart",
      "-c:a",
      "aac",
      "-b:a",
      "192k",
      "-ar",
      "48000",
      "-ac",
      "2",
      "-shortest",
      cli.outVideo,
    ];

    ffmpegProc = spawn("ffmpeg", ffmpegArgs, {
      stdio: ["pipe", "inherit", "pipe"],
    });

    let ffmpegStderr = "";
    ffmpegProc.stderr.on("data", (chunk) => {
      ffmpegStderr += chunk.toString();
    });

    const ffmpegExitPromise = new Promise((resolve, reject) => {
      ffmpegProc.on("error", reject);
      ffmpegProc.on("close", (code) => {
        if (code === 0) resolve();
        else reject(new Error(`FFmpeg exited with code ${code}: ${ffmpegStderr.trim()}`));
      });
    });

    // Render frames in parallel ordered batches across workers and stream to ffmpeg stdin
    const batchSize = numWorkers * 2;
    const logStep = Math.max(1, Math.floor(totalFrames / 10));
    let nextReport = logStep;

    for (let baseIdx = 0; baseIdx < totalFrames; baseIdx += batchSize) {
      const count = Math.min(batchSize, totalFrames - baseIdx);
      const batchPromises = [];
      for (let offset = 0; offset < count; offset++) {
        const frameIdx = baseIdx + offset;
        const worker = workers[offset % workers.length];
        const timeSec = frameIdx / fps;
        batchPromises.push(
          worker.page
            .evaluate((t, q) => window.renderFrameToJpeg(t, q), timeSec, jpegQuality)
            .then(decodeDataUrlToBuffer)
        );
      }

      const buffers = await Promise.all(batchPromises);
      for (const buf of buffers) {
        await writeChunk(ffmpegProc.stdin, buf);
      }

      const doneCount = baseIdx + count;
      if (doneCount >= nextReport || doneCount === totalFrames) {
        const pct = Math.round((doneCount / totalFrames) * 100);
        const elapsed = ((Date.now() - tStart) / 1000).toFixed(1);
        log(`Rendered ${doneCount}/${totalFrames} frames (${pct}%) in ${elapsed}s`);
        nextReport += logStep;
      }
    }

    ffmpegProc.stdin.end();
    await ffmpegExitPromise;

    const videoStats = fs.statSync(VIDEO_OUT);
    const totalSec = ((Date.now() - tStart) / 1000).toFixed(1);
    log(
      `Render complete in ${totalSec}s -> ${VIDEO_OUT} (${(videoStats.size / (1024 * 1024)).toFixed(2)} MB)`
    );
  } finally {
    if (ffmpegProc && !ffmpegProc.killed && ffmpegProc.exitCode === null) {
      try {
        ffmpegProc.stdin.destroy();
        ffmpegProc.kill("SIGTERM");
      } catch {
        // Ignore cleanup errors.
      }
    }
    await Promise.allSettled(
      workers.map(async (w) => {
        const proc = w.browser.process();
        const closePromise = w.browser.close().catch(() => {});
        const timerPromise = new Promise((resolve) => setTimeout(resolve, 3000));
        await Promise.race([closePromise, timerPromise]);
        if (proc && !proc.killed) {
          try {
            proc.kill("SIGKILL");
          } catch {
            // Ignore process kill errors.
          }
        }
      })
    );
  }
}

main().catch((err) => {
  console.error(`[render] Fatal error: ${err?.stack || err}`);
  process.exit(1);
});
