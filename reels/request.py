"""Asks GitHub Actions for one reel by hand and downloads it.

    python -m reels.request payload.json name out.mp4      (needs GITHUB_TOKEN in .env)
"""
import sys
import time
from pathlib import Path

from alitrends.config import Secrets
from alitrends.reels import ReelStudio

if __name__ == "__main__":
    studio = ReelStudio(Secrets.from_env().github_token)
    name = studio.start(sys.argv[2], Path(sys.argv[1]).read_text(encoding="utf-8"))
    for _ in range(60):
        time.sleep(10)
        if video := studio.collect(name):
            Path(sys.argv[3]).write_bytes(video)
            break
    else:
        raise SystemExit("not ready in time")
