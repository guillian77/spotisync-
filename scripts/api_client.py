#!/usr/bin/env python3
"""Client minimal de l'API Spotisync (v1).

    export SPOTISYNC_URL=http://192.168.1.80:8095
    export SPOTISYNC_API_TOKEN=...

    python scripts/api_client.py ping
    python scripts/api_client.py resolve "bee gees stayin alive"
    python scripts/api_client.py resolve "https://open.spotify.com/album/XXXX"
    python scripts/api_client.py add --json '{"tracks":[{"title":"...","artists":"..."}]}'
    python scripts/api_client.py start --limit 3
    python scripts/api_client.py status
    python scripts/api_client.py stop
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("SPOTISYNC_URL", "http://127.0.0.1:8095").rstrip("/")
TOKEN = os.environ.get("SPOTISYNC_API_TOKEN", "").strip()


def call(path: str, payload: dict | None = None, timeout: int = 120) -> dict:
    if not TOKEN:
        sys.exit("SPOTISYNC_API_TOKEN n'est pas défini")
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        f"{BASE}/api/v1{path}", data=data,
        headers={"X-API-Token": TOKEN, "Content-Type": "application/json"},
        method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")
        sys.exit(f"HTTP {exc.code} : {body}")


def main() -> None:
    p = argparse.ArgumentParser(description="Client de l'API Spotisync")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("ping")
    sub.add_parser("status")
    sub.add_parser("stop")

    r = sub.add_parser("resolve", help="cherche des candidats (aucun téléchargement)")
    r.add_argument("query")
    r.add_argument("--limit", type=int, default=8)

    a = sub.add_parser("add", help="ajoute des pistes à la file")
    a.add_argument("--json", required=True, help='{"tracks":[...]} ou un tableau de pistes')
    a.add_argument("--playlist", default="")

    s = sub.add_parser("start", help="lance le téléchargement")
    s.add_argument("--limit", type=int, default=None)
    s.add_argument("--track-ids", default="", help="identifiants séparés par des virgules")

    args = p.parse_args()

    if args.cmd == "ping":
        out = call("/ping")
    elif args.cmd == "status":
        out = call("/status")
    elif args.cmd == "stop":
        out = call("/downloads", {"action": "stop"})
    elif args.cmd == "resolve":
        out = call("/resolve", {"query": args.query, "limit": args.limit})
    elif args.cmd == "add":
        payload = json.loads(args.json)
        body = payload if isinstance(payload, dict) else {"tracks": payload}
        body.setdefault("playlist", args.playlist)
        out = call("/tracks", body)
    else:
        ids = [int(x) for x in args.track_ids.split(",") if x.strip()] or None
        out = call("/downloads", {"action": "start", "limit": args.limit, "track_ids": ids})

    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
