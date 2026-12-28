"""Asks GitHub Actions for a reel and downloads the finished file; nothing is rendered on this machine.

    python -m reels.request payload.json name out.mp4      (needs GITHUB_TOKEN in .env)
"""
from __future__ import annotations

import io
import os
import sys
import time
import zipfile
from pathlib import Path

import requests
from dotenv import load_dotenv

API = "https://api.github.com/repos/zarif93/AliTrends"


def request_reel(token: str, payload: str, name: str, out: Path, timeout: int = 600) -> Path:
    session = requests.Session()
    session.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})

    def get(path: str, **params) -> dict:
        response = session.get(f"{API}/{path}", params=params, timeout=30)
        response.raise_for_status()
        return response.json()

    name = f"{name}-{int(time.time())}"  # unique, so the run and its file can be told apart
    started = session.post(f"{API}/actions/workflows/reel.yml/dispatches", timeout=30,
                           json={"ref": "main", "inputs": {"id": name, "payload": payload}})
    if not started.ok:
        raise RuntimeError(f"GitHub refused the request: {started.status_code} {started.json().get('message')}")
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(10)
        runs = get("actions/workflows/reel.yml/runs", per_page=20)["workflow_runs"]
        run = next((r for r in runs if r["display_title"] == f"reel {name}"), None)
        if not run or run["status"] != "completed":
            continue
        if run["conclusion"] != "success":
            raise RuntimeError(f"reel run {run['conclusion']}: {run['html_url']}")
        artifact = get(f"actions/runs/{run['id']}/artifacts")["artifacts"][0]
        archive = session.get(artifact["archive_download_url"], timeout=120)
        archive.raise_for_status()
        with zipfile.ZipFile(io.BytesIO(archive.content)) as z:
            out.write_bytes(z.read(f"{name}.mp4"))
            out.with_suffix(".jpg").write_bytes(z.read("preview.jpg"))  # a strip of frames, to check the result
        return out
    raise TimeoutError("reel was not ready in time")


if __name__ == "__main__":
    load_dotenv()
    print(request_reel(os.environ["GITHUB_TOKEN"], Path(sys.argv[1]).read_text(encoding="utf-8"),
                       sys.argv[2], Path(sys.argv[3])))
