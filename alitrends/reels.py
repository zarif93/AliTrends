"""Vertical product videos, rendered on GitHub Actions (reels/render.py). This machine only asks and downloads:
rendering here once took the whole server down."""
from __future__ import annotations

import io
import json
import re
import time
import zipfile

import requests

from .aliexpress import Product
from .config import Market
from .render import LABELS, money

REPO_API = "https://api.github.com/repos/zarif93/AliTrends"
_EMOJI = re.compile(r"[^\w\s.,!?%&'\"’״׳:/+\-–()¡¿#]")


class ReelError(RuntimeError):
    """The reel will not come; post the photo instead."""


def reel_payload(product: Product, copy: dict, market: Market) -> str:
    """What reels/render.py needs, with exact prices from the product (never from the model)."""
    clean = lambda text: " ".join(_EMOJI.sub(" ", text).split())
    discounted = product.discount > 0 and product.original_price > product.price
    return json.dumps({
        "language": market.language, "rtl": market.rtl,
        "headline": clean(copy["hook"]), "points": [clean(p) for p in copy["points"]],
        "price": money(product.price, product.currency),
        "old_price": money(product.original_price, product.currency) if discounted else "",
        "discount": product.discount if discounted else 0,
        "cta": LABELS[market.language]["below"],
        "images": list(product.images or (product.image_url,))[:5],
    }, ensure_ascii=False)


class ReelStudio:
    def __init__(self, token: str | None, session: requests.Session | None = None):
        self._token = token
        self._session = session or requests.Session()
        self._runs: dict[str, int] = {}

    def available(self) -> bool:
        return bool(self._token)

    def _call(self, method: str, url: str, **kwargs) -> requests.Response:
        return self._session.request(method, url if url.startswith("http") else f"{REPO_API}/{url}", timeout=30, headers={
            "Authorization": f"Bearer {self._token}", "Accept": "application/vnd.github+json"}, **kwargs)

    def start(self, name: str, payload: str) -> str:
        """Ask for a reel; returns the name to collect it by."""
        name = f"{re.sub(r'[^A-Za-z0-9_-]', '-', name)[:40]}-{int(time.time())}"
        try:
            response = self._call("POST", "actions/workflows/reel.yml/dispatches",
                                  json={"ref": "main", "inputs": {"id": name, "payload": payload}})
        except requests.RequestException as exc:
            raise ReelError(f"GitHub unreachable: {exc}") from exc
        if not response.ok:
            raise ReelError(f"GitHub refused the reel: HTTP {response.status_code}")
        return name

    def collect(self, name: str) -> bytes | None:
        """The finished mp4, or None while it is still being made."""
        try:
            if name not in self._runs:
                runs = self._call("GET", "actions/workflows/reel.yml/runs", params={"per_page": 15}).json()
                run = next((r for r in runs.get("workflow_runs", []) if r["display_title"] == f"reel {name}"), None)
                if not run:
                    return None
                self._runs[name] = run["id"]
            run_id = self._runs[name]
            run = self._call("GET", f"actions/runs/{run_id}").json()
            if run.get("status") != "completed":
                return None
            self._runs.pop(name)
            if run.get("conclusion") != "success":
                raise ReelError(f"rendering {run.get('conclusion')}: {run.get('html_url')}")
            artifact = self._call("GET", f"actions/runs/{run_id}/artifacts").json()["artifacts"][0]
            archive = self._call("GET", artifact["archive_download_url"])
            archive.raise_for_status()
            with zipfile.ZipFile(io.BytesIO(archive.content)) as z:
                return z.read(f"{name}.mp4")
        except (requests.RequestException, ValueError):
            return None  # a network hiccup: ask again until the caller's deadline
        except (KeyError, IndexError, zipfile.BadZipFile) as exc:
            raise ReelError(f"unexpected answer from GitHub: {exc!r}") from exc
