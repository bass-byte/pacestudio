#!/usr/bin/env python3
"""Keeps a running count of Pace downloads, even though each release replaces the installers.

GitHub counts downloads per installer file, and the count starts again at 0 every time the
release workflow uploads a new build of that file. So this script writes down every file's
count (its GitHub id, name and number) into ``downloads.jsonl`` on the ``stats`` branch of
bass-byte/pacestudio. A replaced file keeps the last count it was seen with, a new file starts
its own line, and the total is the sum of every file ever seen.

Run by:
- a schedule in bass-byte/pacestudio (.github/workflows/download-stats.yml), every 6 hours;
- the release workflow in bass-byte/Pace, right before it replaces the installers.

Standard library only. Needs GH_TOKEN (or GITHUB_TOKEN) with write access to the repo's contents.
``--dry-run`` prints what it would add and writes nothing.

The same file lives in two places: Pace's scripts/download_stats.py and pacestudio's
tools/download_stats.py. Edit both identically.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

REPO = "bass-byte/pacestudio"
BRANCH = "stats"
LEDGER = "downloads.jsonl"
API = "https://api.github.com"


def platform_of(name: str) -> str:
    """Mac, Windows or Linux, from an installer's file name."""
    low = name.lower()
    if "macos" in low or low.endswith(".dmg"):
        return "Mac"
    if "windows" in low or low.endswith(".exe"):
        return "Windows"
    if "linux" in low or low.endswith((".appimage", ".tar.gz")):
        return "Linux"
    return "Other"


def parse_ledger(text: str) -> list[dict]:
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue  # a damaged line never stops the count
    return rows


def last_counts(rows: list[dict]) -> dict[int, int]:
    """Highest count written down for each installer file (by its GitHub id)."""
    seen: dict[int, int] = {}
    for r in rows:
        aid = r.get("asset_id")
        if aid is None:
            continue
        seen[aid] = max(seen.get(aid, 0), int(r.get("count", 0)))
    return seen


def new_rows(rows: list[dict], releases: list[dict], now: str) -> list[dict]:
    """Rows for files that are new or whose count went up since they were last written down."""
    seen = last_counts(rows)
    out = []
    for rel in releases:
        for a in rel.get("assets", []):
            aid, count = a["id"], int(a.get("download_count", 0))
            if aid in seen and count <= seen[aid]:
                continue
            out.append({"t": now, "release": rel.get("tag_name"), "asset_id": aid,
                        "name": a["name"], "platform": platform_of(a["name"]),
                        "count": count, "uploaded": a.get("created_at")})
    return out


def totals(rows: list[dict]) -> dict[str, int]:
    """All-time downloads per platform: every file's last count, added up."""
    best: dict[int, dict] = {}
    for r in rows:
        aid = r.get("asset_id")
        if aid is None:
            continue
        if aid not in best or int(r["count"]) >= int(best[aid]["count"]):
            best[aid] = r
    out: dict[str, int] = {}
    for r in best.values():
        p = r.get("platform") or platform_of(r.get("name", ""))
        out[p] = out.get(p, 0) + int(r["count"])
    return out


# --- GitHub -------------------------------------------------------------------------------

def _call(method: str, path: str, token: str, body: dict | None = None):
    req = urllib.request.Request(API + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "pace-download-stats")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read() or b"null")


def fetch_releases(token: str) -> list[dict]:
    return _call("GET", f"/repos/{REPO}/releases?per_page=100", token)


def read_ledger(token: str) -> tuple[str, str | None]:
    """The ledger's text and its version id (None when it doesn't exist yet)."""
    try:
        f = _call("GET", f"/repos/{REPO}/contents/{LEDGER}?ref={BRANCH}", token)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return "", None
        raise
    return base64.b64decode(f["content"]).decode(), f["sha"]


def ensure_branch(token: str) -> None:
    try:
        _call("GET", f"/repos/{REPO}/branches/{BRANCH}", token)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        main = _call("GET", f"/repos/{REPO}/git/ref/heads/main", token)
        _call("POST", f"/repos/{REPO}/git/refs", token,
              {"ref": f"refs/heads/{BRANCH}", "sha": main["object"]["sha"]})


def run(dry_run: bool = False) -> int:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if not token and not dry_run:
        print("GH_TOKEN is not set", file=sys.stderr)
        return 2
    if not dry_run:
        ensure_branch(token)
    for attempt in range(6):          # several release jobs can run this at the same moment
        text, sha = read_ledger(token) if (token or not dry_run) else ("", None)
        rows = parse_ledger(text)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        add = new_rows(rows, fetch_releases(token), now)
        if not add:
            print("Nothing new.", totals(rows))
            return 0
        lines = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in add)
        if dry_run:
            print(lines, end="")
            print("Totals would be:", totals(rows + add))
            return 0
        if text and not text.endswith("\n"):
            text += "\n"
        body = {"message": f"Download counts {now}", "branch": BRANCH,
                "content": base64.b64encode((text + lines).encode()).decode()}
        if sha:
            body["sha"] = sha
        try:
            _call("PUT", f"/repos/{REPO}/contents/{LEDGER}", token, body)
        except urllib.error.HTTPError as e:
            if e.code in (409, 422) and attempt < 5:   # someone else wrote first: read again
                time.sleep(2 + attempt * 2)
                continue
            raise
        print(f"Wrote {len(add)} row(s).", totals(rows + add))
        return 0
    return 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="print what would be added")
    sys.exit(run(ap.parse_args().dry_run))
