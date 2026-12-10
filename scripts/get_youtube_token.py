#!/usr/bin/env python3
"""Generate an OAuth2 refresh token for WonderTale Kids YouTube uploads.

Usage:
  python scripts/get_youtube_token.py --client-secrets client_secret.json
  # OR using environment variables / flags:
  YOUTUBE_CLIENT_ID=... YOUTUBE_CLIENT_SECRET=... python scripts/get_youtube_token.py
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
]
DEFAULT_EXPECTED_CHANNEL = "WonderTale Kids"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="OAuth2 refresh token generator for WonderTale Kids YouTube channel"
    )
    parser.add_argument(
        "--client-secrets",
        type=Path,
        default=None,
        help="Path to Google Cloud OAuth 2.0 Desktop client_secret.json",
    )
    parser.add_argument(
        "--client-id",
        default=os.environ.get("YOUTUBE_CLIENT_ID", ""),
        help="OAuth2 Client ID (alternative to --client-secrets)",
    )
    parser.add_argument(
        "--client-secret",
        default=os.environ.get("YOUTUBE_CLIENT_SECRET", ""),
        help="OAuth2 Client Secret (alternative to --client-secrets)",
    )
    parser.add_argument(
        "--expected-channel",
        default=os.environ.get("EXPECTED_CHANNEL_NAME", DEFAULT_EXPECTED_CHANNEL),
        help="Expected YouTube channel name to verify after OAuth login",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not automatically open browser; print authorization URL instead",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Optional local JSON file to write token credentials (never commit to git)",
    )
    return parser.parse_args()


def build_flow(args: argparse.Namespace) -> tuple[InstalledAppFlow, str, str]:
    if args.client_secrets is not None:
        if not args.client_secrets.is_file():
            raise FileNotFoundError(f"Client secrets file not found: {args.client_secrets}")
        raw = json.loads(args.client_secrets.read_text(encoding="utf-8"))
        section = raw.get("installed") or raw.get("web") or {}
        cid = section.get("client_id", "")
        csec = section.get("client_secret", "")
        flow = InstalledAppFlow.from_client_secrets_file(str(args.client_secrets), scopes=SCOPES)
        return flow, cid, csec

    cid = args.client_id.strip()
    csec = args.client_secret.strip()
    if not (cid and csec):
        raise SystemExit(
            "Provide --client-secrets path/to/client_secret.json OR set "
            "YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET."
        )

    client_config: dict[str, Any] = {
        "installed": {
            "client_id": cid,
            "client_secret": csec,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": ["http://localhost"],
        }
    }
    flow = InstalledAppFlow.from_client_config(client_config, scopes=SCOPES)
    return flow, cid, csec


def main() -> int:
    args = parse_args()
    flow, client_id, client_secret = build_flow(args)

    print("\nSign in with the Google account that owns the 'WonderTale Kids' YouTube channel.\n")
    creds = flow.run_local_server(
        host="localhost",
        port=0,
        access_type="offline",
        prompt="consent",
        open_browser=not args.no_browser,
    )

    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
    resp = youtube.channels().list(part="snippet", mine=True).execute()
    items = resp.get("items", [])
    if not items:
        print("ERROR: Authenticated Google account has no YouTube channel.", file=sys.stderr)
        return 1

    channel_title = items[0]["snippet"]["title"].strip()
    channel_id = items[0]["id"]
    print(f"Authenticated YouTube Channel: '{channel_title}' (ID: {channel_id})")

    expected = args.expected_channel.strip()
    if expected and channel_title != expected:
        print(
            f"WARNING: Channel title '{channel_title}' does not match EXPECTED_CHANNEL_NAME '{expected}'.",
            file=sys.stderr,
        )

    if not creds.refresh_token:
        print(
            "WARNING: No refresh_token returned. Revoke app access in Google Account permissions and re-run.",
            file=sys.stderr,
        )
        return 1

    print("\n=== Add these to GitHub Actions Secrets ===")
    print(f"YOUTUBE_CLIENT_ID={client_id or creds.client_id}")
    print(f"YOUTUBE_CLIENT_SECRET={client_secret or creds.client_secret}")
    print(f"YOUTUBE_REFRESH_TOKEN={creds.refresh_token}")

    if args.out is not None:
        payload = {
            "channel_title": channel_title,
            "channel_id": channel_id,
            "client_id": client_id or creds.client_id,
            "client_secret": client_secret or creds.client_secret,
            "refresh_token": creds.refresh_token,
            "scopes": SCOPES,
        }
        args.out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"\nSaved token details to {args.out}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
