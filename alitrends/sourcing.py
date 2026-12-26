"""Choosing which product to post: fetch candidate pools from the API, filter, score, de-duplicate."""
from __future__ import annotations

import logging
import math
import random
import time
from dataclasses import dataclass, replace

from .aliexpress import AliExpressClient, AliExpressError, Product, item_url
from .config import CATEGORIES, MAIN, PER_USD, Market, Tuning
from .storage import Storage

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class QualityBar:
    min_rating: float = 4.5
    min_sales: int = 100
    max_discount: int = 100  # above ~80% the price is usually a new-user deal most buyers won't get


def score(p: Product) -> float:
    """Higher is better: real discounts, proven demand, happy buyers, and what pays us."""
    rating = p.rating or 4.5
    return (
        p.discount * 1.0                       # 0..90
        + math.log10(max(p.sales, 1)) * 12     # 100 sales -> 24, 10k -> 48
        + (rating - 4.5) * 40                  # 4.5 -> 0, 5.0 -> 20
        + p.commission_rate * 1.5              # 7% -> ~10
    )


def passes(p: Product, bar: QualityBar, market: Market, min_discount: int | None = None) -> bool:
    return (
        p.sales >= bar.min_sales
        and (market.min_discount if min_discount is None else min_discount) <= p.discount <= bar.max_discount
        and (p.rating is None or p.rating >= bar.min_rating)
    )


def blacklisted(p: Product, product_ids: set[str], keywords: list[str]) -> bool:
    title = p.title.lower()
    return p.product_id in product_ids or any(word in title for word in keywords)


def price_usd(p: Product) -> float:
    return float(p.price) / PER_USD.get(p.currency, 1.0)


def expected_commission(p: Product) -> float:
    """US dollars earned if one unit sells."""
    return price_usd(p) * p.commission_rate / 100


def rank_key(p: Product, price_range: tuple[int, int] | None = None) -> tuple[bool, float, bool, float]:
    """Products in the preferred price range (US dollars) first, then by what a sale earns; hot and score break ties."""
    in_range = price_range is not None and price_range[0] <= price_usd(p) <= price_range[1]
    return (in_range, round(expected_commission(p), 2), p.hot, score(p))


class ProductSource:
    HOT_BACKOFF_SECONDS = 6 * 3600  # after a hotproduct.query failure, use only product.query for a while

    def __init__(self, client: AliExpressClient, storage: Storage, *, pool_ttl: int,
                 cooldown_days: int, pages: int = 2, bar: QualityBar = QualityBar(), top_k: int = 15,
                 min_candidates: int = 30, hot_enabled: bool = True,
                 min_discounts: dict[str, int] | None = None, price_range: tuple[int, int] | None = None):
        self._client = client
        self._storage = storage
        self._ttl = pool_ttl
        self._cooldown_days = cooldown_days
        self._pages = pages
        self._bar = bar
        self._top_k = top_k
        self._min_candidates = min_candidates
        self._hot_enabled = hot_enabled
        self._min_discounts = dict(min_discounts or {})
        self._price_range = price_range  # preferred, US dollars
        self._hot_disabled_until = 0.0
        self._pools: dict[tuple[str, str], tuple[float, list[Product]]] = {}

    def configure(self, tuning: Tuning) -> None:
        """Apply panel settings; cached pools are dropped when the filters that built them change."""
        bar = QualityBar(min_rating=tuning.min_rating, min_sales=tuning.min_sales, max_discount=tuning.max_discount)
        discounts = dict(tuning.min_discount)
        price_range = (tuning.target_price_min, tuning.target_price_max) if tuning.target_price_max > 0 else None
        if (bar, tuning.hot_products_enabled, discounts, price_range) != (
                self._bar, self._hot_enabled, self._min_discounts, self._price_range):
            self._pools.clear()
        self._price_range = price_range
        self._bar, self._hot_enabled, self._min_discounts = bar, tuning.hot_products_enabled, discounts
        self._ttl = tuning.pool_ttl_seconds
        self._cooldown_days = tuning.repost_cooldown_days

    def pool(self, market: Market, category: str) -> list[Product]:
        """Filtered candidates for a market+category, best first (see rank_key), cached for `pool_ttl` seconds."""
        if category == MAIN:
            merged: dict[str, Product] = {}
            for cat in CATEGORIES:
                for p in self.pool(market, cat):
                    merged.setdefault(p.product_id, p)
            return self._ranked(merged)

        key = (market.language, category)
        cached = self._pools.get(key)
        if cached and time.monotonic() - cached[0] < self._ttl:
            return cached[1]

        products: dict[str, Product] = {}
        hot_count = 0
        if self._hot_enabled and time.monotonic() >= self._hot_disabled_until:
            self._collect(market, category, products, hot=True)
            hot_count = len(products)
        if len(products) < self._min_candidates:
            self._collect(market, category, products, hot=False)
        if self._price_range and len(products) < self._min_candidates:  # too few in the range: any price
            self._collect(market, category, products, hot=False, any_price=True)

        ranked = self._ranked(products)
        if ranked or not cached:
            self._pools[key] = (time.monotonic(), ranked)
        else:
            log.warning("Empty refresh for %s/%s, keeping previous pool", market.language, category)
            ranked = cached[1]
        log.info("Pool %s/%s: %d candidates (%d hot)", market.language, category, len(ranked), hot_count)
        return ranked

    def _ranked(self, products: dict[str, Product]) -> list[Product]:
        return sorted(products.values(), key=lambda p: rank_key(p, self._price_range), reverse=True)

    def _collect(self, market: Market, category: str, into: dict[str, Product], *, hot: bool,
                 any_price: bool = False) -> None:
        """Add passing products from up to `pages` pages; products already collected (e.g. hot) win."""
        fetch = self._client.hot_products if hot else self._client.search_products
        prices = {}
        if self._price_range and not any_price:
            low, high = (usd * PER_USD.get(market.currency, 1.0) for usd in self._price_range)
            prices = {"min_price": low, "max_price": high}
        for page in range(1, self._pages + 1):
            try:
                batch = fetch(category_ids=CATEGORIES[category], language=market.api_language,
                              currency=market.currency, country=market.country, page=page, **prices)
            except AliExpressError as exc:
                if hot:
                    self._hot_disabled_until = time.monotonic() + self.HOT_BACKOFF_SECONDS
                    log.warning("Hot products unavailable (%s); using product.query only for %dh",
                                exc, self.HOT_BACKOFF_SECONDS // 3600)
                else:
                    log.error("Fetching %s/%s page %d failed: %s", market.language, category, page, exc)
                return
            min_discount = self._min_discounts.get(market.language)
            for p in batch:
                if passes(p, self._bar, market, min_discount):
                    into.setdefault(p.product_id, p)
            if not batch:
                return

    def pick(self, market: Market, category: str, channel_key: str,
             tracking_id: str | None = None) -> Product | None:
        """Pick a fresh product for a channel: weighted-random among the best not posted recently."""
        seen = self._storage.recently_published(channel_key, self._cooldown_days)
        banned_ids, banned_words = self._storage.blacklist_sets()
        fresh = [p for p in self.pool(market, category)
                 if p.product_id not in seen and not blacklisted(p, banned_ids, banned_words)][: self._top_k]
        if not fresh:
            return None
        # Rank-weighted so the best deals win most of the time without the channel feeling repetitive.
        weights = [1 / (rank + 2) for rank in range(len(fresh))]
        product = random.choices(fresh, weights=weights, k=1)[0]
        return self.with_link(product, tracking_id)

    def with_link(self, product: Product, tracking_id: str | None = None) -> Product:
        """Short link; with a channel's own tracking id the link is built from the plain item page."""
        if tracking_id:
            plain = item_url(product.product_id)
            link = self._client.short_link(plain, tracking_id)
            if link == plain:  # no link under that id: the default one still pays, a plain page doesn't
                link = self._client.short_link(product.promotion_link)
        else:
            link = self._client.short_link(product.promotion_link)
        return replace(product, promotion_link=link)
