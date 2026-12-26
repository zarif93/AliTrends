from decimal import Decimal

import pytest

from alitrends.aliexpress import AliExpressClient, AliExpressError, Product, sign

RAW = {
    "product_id": 1005007038638226,
    "product_title": "Original Lenovo LP40 Wireless Headphones",
    "product_main_image_url": "https://ae01.alicdn.com/kf/x.jpg",
    "promotion_link": "https://s.click.aliexpress.com/e/_abc",
    "target_sale_price": "6.66",
    "target_original_price": "13.88",
    "target_sale_price_currency": "USD",
    "discount": "52%",
    "evaluate_rate": "98.0%",
    "lastest_volume": 31806,
    "commission_rate": "7.0%",
    "first_level_category_name": "Consumer Electronics",
}


def test_sign_is_sorted_hmac_sha256_uppercase():
    # Order of insertion must not matter.
    a = sign({"b": "2", "a": "1"}, "secret")
    b = sign({"a": "1", "b": "2"}, "secret")
    assert a == b and a.isupper() and len(a) == 64


def test_product_parsing():
    p = Product.from_api(RAW)
    assert p.product_id == "1005007038638226"
    assert p.price == Decimal("6.66") and p.original_price == Decimal("13.88")
    assert p.discount == 52 and p.rating == 4.9 and p.sales == 31806 and p.commission_rate == 7.0


@pytest.mark.parametrize("missing", ["promotion_link", "product_main_image_url", "target_sale_price"])
def test_product_without_essentials_is_skipped(missing):
    raw = {k: v for k, v in RAW.items() if k != missing}
    assert Product.from_api(raw) is None


def test_error_response_raises():
    with pytest.raises(AliExpressError, match="InsufficientPermission"):
        AliExpressClient._unwrap("x.y", {"error_response": {"code": "InsufficientPermission", "msg": "nope"}})


def test_unwrap_returns_result():
    data = {"x_y_response": {"resp_result": {"resp_code": 200, "result": {"products": {}}}}}
    assert AliExpressClient._unwrap("x.y", data) == {"products": {}}


def test_rate_limit_is_retryable_error():
    from alitrends.aliexpress import RateLimited
    with pytest.raises(RateLimited):
        AliExpressClient._unwrap("x.y", {"error_response": {"code": "ApiCallLimit", "msg": "slow down"}})


@pytest.mark.parametrize("url,expected", [
    ("https://www.aliexpress.com/item/1005006760481532.html?spm=a2g0o", "1005006760481532"),
    ("https://he.aliexpress.com/item/1005006760481532.html", "1005006760481532"),
    ("https://m.aliexpress.com/p/detail?productIds=1005006760481532", "1005006760481532"),
    ("1005006760481532", "1005006760481532"),
])
def test_product_id_from_url(url, expected):
    from alitrends.aliexpress import product_id_from_url
    assert product_id_from_url(url) == expected


def test_parse_order_handles_field_variants():
    from alitrends.aliexpress import parse_order
    order = parse_order({"order_id": 11, "sub_order_id": 12, "tracking_id": "he_main", "paid_amount": "1,020.50",
                         "estimated_paid_commission": "71.4", "order_status": "Payment Completed",
                         "created_time": "2026-09-20 10:00:00", "settled_currency": "USD"})
    assert order["order_key"] == "12" and order["tracking_id"] == "he_main"
    assert order["paid_amount"] == 1020.5 and order["commission"] == 71.4
    assert parse_order({"tracking_id": "x"}) is None


def test_product_video_url():
    assert Product.from_api(RAW).video_url == ""
    assert Product.from_api({**RAW, "product_video_url": "https://v/x.mp4"}).video_url == "https://v/x.mp4"


def test_parse_order_amounts_in_cents():
    from alitrends.aliexpress import parse_order
    order = parse_order({"order_id": 1, "paid_amount": 382, "estimated_paid_commission": 26})
    assert order["paid_amount"] == 3.82 and order["commission"] == 0.26
    assert parse_order({"order_id": 1, "paid_amount": "382"})["paid_amount"] == 3.82


@pytest.mark.parametrize("hot, base, expected", [("0.0%", "7.0%", 7.0), (None, "7.0%", 7.0), ("10.0%", "7.0%", 10.0)])
def test_zero_boost_uses_the_base_commission(hot, base, expected):
    p = Product.from_api({**RAW, "hot_product_commission_rate": hot, "commission_rate": base})
    assert p.commission_rate == expected


def test_sub_id_marks_affiliate_links_only():
    from alitrends.aliexpress import with_sub_id
    short = "https://s.click.aliexpress.com/e/_abc"
    assert with_sub_id(short, "English/Toys & Kids", "facebook") == f"{short}?cn=English-Toys-Kids&cv=facebook"
    assert with_sub_id(f"{short}?a=1", "Hebrew/main", "telegram") == f"{short}?a=1&cn=Hebrew-main&cv=telegram"
    assert with_sub_id("https://www.aliexpress.com/item/1.html", "Hebrew/main", "telegram").endswith("/1.html")


@pytest.mark.parametrize("raw, expected", [("{}", None), (None, None), ({}, None), ('{"cn":"a"}', '{"cn":"a"}'),
                                           ({"cn": "a"}, '{"cn": "a"}')])
def test_order_sub_id(raw, expected):
    from alitrends.aliexpress import parse_order
    assert parse_order({"order_id": 1, "custom_parameters": raw})["sub_id"] == expected
