import io
import json
import zipfile
from dataclasses import replace
from decimal import Decimal

import pytest

from alitrends.aliexpress import Product
from alitrends.config import MARKETS
from alitrends.reels import ReelError, ReelStudio, reel_payload

PRODUCT = Product("1", "t", "main.jpg", "https://s.click/e/x", Decimal("24.90"), Decimal("51.00"), "ILS", 51, 4.9,
                  1250, 7.0, "c", images=tuple(f"{n}.jpg" for n in range(7)))
TEXT = {"hook": "🔥 וואו, איזה תיק!", "points": ["קל", "גדול", "יפה"]}


def test_payload_has_exact_prices_and_no_emoji():
    data = json.loads(reel_payload(PRODUCT, TEXT, MARKETS["Hebrew"]))
    assert (data["price"], data["old_price"], data["discount"], data["rtl"]) == ("₪24.90", "₪51.00", 51, True)
    assert data["headline"] == "וואו, איזה תיק!" and len(data["images"]) == 5


def test_payload_without_a_discount():
    data = json.loads(reel_payload(replace(PRODUCT, discount=0, images=()), TEXT, MARKETS["Russian"]))
    assert (data["old_price"], data["discount"], data["images"]) == ("", 0, ["main.jpg"])


class Reply:
    def __init__(self, data=None, content=b"", ok=True):
        self._data, self.content, self.ok, self.status_code = data, content, ok, 204 if ok else 403

    def json(self):
        return self._data

    def raise_for_status(self):
        pass


class Session:
    def __init__(self, status="completed", conclusion="success", ok=True):
        self.status, self.conclusion, self.ok, self.name = status, conclusion, ok, ""

    def request(self, method, url, timeout, headers, json=None, params=None):
        if url.endswith("/dispatches"):
            self.name = json["inputs"]["id"]
            return Reply(ok=self.ok)
        if url.endswith("/runs"):
            return Reply({"workflow_runs": [{"display_title": f"reel {self.name}", "id": 7}]})
        if url.endswith("/runs/7"):
            return Reply({"status": self.status, "conclusion": self.conclusion, "html_url": "u"})
        if url.endswith("/artifacts"):
            return Reply({"artifacts": [{"archive_download_url": "https://zip"}]})
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as z:
            z.writestr(f"{self.name}.mp4", b"mp4")
        return Reply(content=data.getvalue())


def test_reel_is_requested_and_collected():
    studio = ReelStudio("t", Session())
    name = studio.start("Hebrew/Toys & Kids", "{}")
    assert "/" not in name and " " not in name
    assert studio.collect(name) == b"mp4"


def test_reel_still_rendering_failed_or_refused():
    studio = ReelStudio("t", Session(status="in_progress"))
    assert studio.collect(studio.start("a", "{}")) is None
    studio = ReelStudio("t", Session(conclusion="failure"))
    with pytest.raises(ReelError):
        studio.collect(studio.start("a", "{}"))
    with pytest.raises(ReelError):
        ReelStudio("t", Session(ok=False)).start("a", "{}")
    assert not ReelStudio(None).available()
