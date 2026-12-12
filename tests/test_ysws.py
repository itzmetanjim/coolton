"""agent.tools.ysws: live YSWS programs and shop prices, from each source's real shape."""

from unittest.mock import Mock

import pytest

from agent.tools import ysws

FORGE_PAGE = ('<html><script data-page="app" type="application/json">{"props":{"shop_items":'
              '[{"name":"$5 on Steam","description":"stackable","coin_cost":10.0}]}}</script></html>')
RESPONSES = {
    "https://hackclub.com/api/v1/events?status=ongoing&limit=100": {"data": [{
        "name": "Phantom", "description": "Build anything, go to Philadelphia", "url": "https://phantom.hackclub.com?source=programs",
        "startDate": "2026-08-06", "endDate": "2027-02-28", "slackChannel": "phantom", "projectTypes": ["Software"],
        "inPerson": {"location": "Philadelphia"}}]},
    "https://hackclub.com/api/v1/events?status=upcoming&limit=100": {"data": [{
        "name": "Uplink", "description": "Hardware hackathons", "startDate": "2027-01-01", "projectTypes": ["Electronics"]}]},
    "https://phantom.hackclub.com/api/shop": {"products": [
        {"name": "laptop grant", "description": "$50 towards a laptop", "priceHours": 10, "available": True,
         "prices": {"us": {"priceHours": 10}, "in": {"priceHours": 8}}, "countries": {"blocked": ["RU"]}},
        {"name": "PS5", "description": "console", "priceHours": 150, "available": True, "blackMarket": True},
        {"name": "gone", "description": "laptop", "priceHours": 1, "available": False}]},
    "https://taiyaki.hackclub.com/api/shop/items": [
        {"name": "Laptop sleeve", "description": "", "cost": 5, "regions": [], "isActive": True, "isDraft": False},
        {"name": "draft laptop", "description": "", "cost": 1, "regions": [], "isActive": True, "isDraft": True}],
    "https://tty.hackclub.com/api/shop/catalog": {"rate": {"rate": 7}, "prizes": [
        {"name": "Sticker sheet", "description": "stickers", "shells": 21, "available": True, "per": None}]},
    "https://torque.hackclub.com/api/shop/marquee": [{"name": "$10 Filament Grant", "description": "filament", "price": 100}],
    "https://forge.hackclub.com/shop": FORGE_PAGE,
}


@pytest.fixture(autouse=True)
def fake_sources(monkeypatch):
    ysws._cache.clear()
    calls = []

    def get(url):
        calls.append(url)
        body = RESPONSES[url]
        if isinstance(body, Exception):
            raise body
        return Mock(json=lambda: body, text=body if isinstance(body, str) else "")

    monkeypatch.setattr(ysws, "_get", get)
    yield calls
    ysws._cache.clear()


def test_a_query_finds_items_across_shops_cheapest_first_without_unavailable_ones():
    result = ysws.lookup("laptop")
    shop = result.split("Shop items")[1]
    assert shop.index("[taiyaki] Laptop sleeve: 5h") < shop.index("[phantom] laptop grant: 10h (100 fragments)")
    assert "regional prices: us 10h, in 8h" in shop and "not in RU" in shop
    assert "gone" not in shop and "draft laptop" not in shop


def test_shop_specific_details_are_kept():
    phantom = ysws.lookup(program="phantom")
    assert "*Phantom* (ongoing, 2026-08-06 to 2027-02-28)" in phantom and "channel: #phantom" in phantom
    assert "site: https://phantom.hackclub.com" in phantom and "?source=" not in phantom
    assert "black-market item" in phantom
    assert "Laptop sleeve" not in phantom  # only Phantom's shop
    assert "21 shells (~3.0h at 7 shells/h)" in ysws.lookup(program="tty")
    assert "10 coins (rest-of-world price)" in ysws.lookup(program="forge")
    assert "full shop needs a login" in ysws.lookup(program="torque")


def test_no_arguments_lists_programs_and_shops():
    result = ysws.lookup()
    assert "*Phantom*" in result and "*Uplink* (upcoming" in result
    assert "phantom (2 items)" in result and "forge (1 items)" in result


def test_sources_are_cached_and_a_failure_is_named_but_old_data_kept(fake_sources, monkeypatch):
    ysws.lookup("laptop")
    first = len(fake_sources)
    ysws.lookup("laptop")
    assert len(fake_sources) == first  # cached
    monkeypatch.setattr(ysws, "CACHE_SECONDS", -1)
    RESPONSES_BACKUP = RESPONSES["https://phantom.hackclub.com/api/shop"]
    RESPONSES["https://phantom.hackclub.com/api/shop"] = ConnectionError("down")
    try:
        result = ysws.lookup("laptop")
    finally:
        RESPONSES["https://phantom.hackclub.com/api/shop"] = RESPONSES_BACKUP
    assert "laptop grant" in result  # last good copy
    assert "Failed just now" in result and "phantom (ConnectionError: down)" in result
