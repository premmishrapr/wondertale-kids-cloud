#!/usr/bin/env node
/**
 * WonderTale Kids — Multi-worker Puppeteer + FFmpeg 9:16 Renderer (render.mjs).
 *
 * Auto-detects Chrome/Chromium/Edge across Linux, Windows, and macOS, drives
 * compositor.html across parallel Puppeteer worker pages with full story &
 * scene direction metadata, captures a crisp cover thumbnail, and pipes raw
 * JPEG frames into FFmpeg muxed with audio/mix.m4a -> output/short.mp4.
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
const MIX_PATH = path.join(AUDIO_DIR, "mix.m4a");
const COMPOSITOR_PATH = path.join(__dirname, "compositor.html");
const VIDEO_OUT = path.join(OUTPUT_DIR, "short.mp4");
const THUMB_OUT = path.join(OUTPUT_DIR, "thumbnail.jpg");

function log(msg) {
  const ts = new Date().toTimeString().slice(0, 8);
  console.log(`[${ts}] [render] ${msg}`);
}

function parseCliArgs(argv) {
  const args = { workers: null, quality: 0.92 };
  for (let i = 2; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--workers" && argv[i + 1]) {
      const parsed = Number(argv[++i]);
      if (Number.isFinite(parsed) && parsed > 0) args.workers = Math.round(parsed);
    } else if (a === "--quality" && argv[i + 1]) {
      const parsed = Number(argv[++i]);
      if (Number.isFinite(parsed)) args.quality = parsed;
    }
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

async function createWorker(executablePath, compositorUrl, config) {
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
  await page.setViewport({ width: 1080, height: 1920, deviceScaleFactor: 1 });
  await page.goto(compositorUrl, { waitUntil: "networkidle0" }).catch(async () => {
    await page.goto(compositorUrl, { waitUntil: "load" });
  });
  await page.evaluate(async () => {
    if (document.fonts && document.fonts.ready) {
      await document.fonts.ready;
    }
  });

  const initRes = await page.evaluate((cfg) => window.initCompositor(cfg), config);
  if (!initRes || !initRes.ok) {
    await browser.close();
    throw new Error("Compositor initialization failed.");
  }
  return { browser, page, initRes };
}

async function writeChunk(stream, buffer) {
  if (stream.destroyed || stream.writableEnded) {
    throw new Error("FFmpeg stdin stream closed unexpectedly.");
  }
  if (!stream.write(buffer)) {
    await once(stream, "drain");
  }
}

async function main() {
  const cli = parseCliArgs(process.argv);

  if (!fs.existsSync(LINES_PATH)) {
    throw new Error(`Missing lines timing file: ${LINES_PATH}`);
  }
  if (!fs.existsSync(MIX_PATH)) {
    throw new Error(`Missing audio mix file: ${MIX_PATH}`);
  }
  if (!fs.existsSync(COMPOSITOR_PATH)) {
    throw new Error(`Missing compositor HTML: ${COMPOSITOR_PATH}`);
  }

  fs.mkdirSync(OUTPUT_DIR, { recursive: true });

  const linesData = JSON.parse(fs.readFileSync(LINES_PATH, "utf8"));
  const scriptData = fs.existsSync(SCRIPT_PATH)
    ? JSON.parse(fs.readFileSync(SCRIPT_PATH, "utf8"))
    : {};

  const fps = Number(linesData.fps || 24);
  const totalDuration = Number(linesData.total_duration || 40);
  const totalFrames = Math.max(1, Math.round(totalDuration * fps));
  const jpegQuality = Math.min(0.98, Math.max(0.65, Number.isFinite(cli.quality) ? cli.quality : 0.92));

  const cpuCount = os.cpus()?.length || 2;
  const envWorkers = Number(process.env.RENDER_WORKERS || 0);
  const requestedWorkers = cli.workers || (Number.isFinite(envWorkers) && envWorkers > 0 ? Math.round(envWorkers) : 0) || (cpuCount >= 4 ? 3 : 2);
  const numWorkers = Math.max(1, Math.min(4, requestedWorkers));

  const executablePath = detectChromeExecutable();
  const compositorUrl = pathToFileURL(COMPOSITOR_PATH).href;
  const scenes = Array.isArray(linesData.scenes) && linesData.scenes.length
    ? linesData.scenes
    : Array.isArray(scriptData.scenes)
      ? scriptData.scenes
      : [];

  const config = {
    fps,
    totalDuration,
    title: scriptData.title || linesData.title || "WonderTale Kids",
    moral: scriptData.moral || linesData.moral || "",
    series: scriptData.series || linesData.series || "WonderTale Classics",
    theme_palette: scriptData.theme_palette || linesData.theme_palette || "sunny_meadow",
    scenes,
    lines: linesData,
    script: scriptData,
  };

  log(
    `Launching ${numWorkers} Puppeteer worker(s) using ${executablePath} (${totalFrames} frames @ ${fps}fps, ${totalDuration.toFixed(2)}s, q=${jpegQuality})`
  );

  const workers = [];
  let ffmpegProc = null;
  const tStart = Date.now();

  try {
    const launched = await Promise.all(
      Array.from({ length: numWorkers }, () => createWorker(executablePath, compositorUrl, config))
    );
    workers.push(...launched);

    const highlightTime = Math.min(Math.max(1.5, totalDuration * 0.62), Math.max(1.5, totalDuration - 1.5));
    const coverDataUrl = await workers[0].page.evaluate(
      (tSec, q) => {
        if (typeof window.renderCoverToJpeg === "function") {
          return window.renderCoverToJpeg(q);
        }
        return window.renderFrameToJpeg(tSec, q);
      },
      highlightTime,
      0.94
    );
    const coverBuf = decodeDataUrlToBuffer(coverDataUrl);
    fs.writeFileSync(THUMB_OUT, coverBuf);
    log(`Saved thumbnail: ${THUMB_OUT} (${(coverBuf.length / 1024).toFixed(1)} KB)`);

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
      MIX_PATH,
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
      "18",
      "-preset",
      "medium",
      "-movflags",
      "+faststart",
      "-c:a",
      "copy",
      "-shortest",
      VIDEO_OUT,
    ];

    ffmpegProc = spawn("ffmpeg", ffmpegArgs, {
      stdio: ["pipe", "inherit", "pipe"],
    });

    let ffmpegStderr = "";
    ffmpegProc.stderr.on("data", (chunk) => {
      ffmpegStderr += chunk.toString();
    });

    let ffmpegFailed = false;
    const ffmpegExitPromise = new Promise((resolve, reject) => {
      ffmpegProc.on("error", (err) => {
        ffmpegFailed = true;
        reject(err);
      });
      ffmpegProc.on("close", (code) => {
        if (code === 0) resolve();
        else {
          ffmpegFailed = true;
          reject(new Error(`FFmpeg exited with code ${code}: ${ffmpegStderr.trim()}`));
        }
      });
    });

    const batchSize = numWorkers * 2;
    const logStep = Math.max(1, Math.floor(totalFrames / 10));
    let nextReport = logStep;

    for (let baseIdx = 0; baseIdx < totalFrames; baseIdx += batchSize) {
      if (ffmpegFailed) break;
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

    if (!ffmpegProc.stdin.writableEnded && !ffmpegProc.stdin.destroyed) {
      ffmpegProc.stdin.end();
    }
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
