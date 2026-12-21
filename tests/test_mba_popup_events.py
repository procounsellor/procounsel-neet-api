"""Anonymous pop-up counters (api/mba/site_popups.py): batch limits, validation, increments, admin stats."""

from __future__ import annotations

import pytest

from api.auth import CurrentAdmin, require_admin
from api.main import EDGE_CACHEABLE, app
from api.mba import site_popups
from api.mba.store import local_date

BASE = "/api/v1/mba"
EVENTS = f"{BASE}/public/popup-events"
SUPER = CurrentAdmin(admin_id="boss@pc.in", email="boss@pc.in", role="superAdmin")
ANALYST = CurrentAdmin(admin_id="an@pc.in", email="an@pc.in", role="mbaAnalyst")
FACULTY = CurrentAdmin(admin_id="fac@pc.in", email="fac@pc.in", role="mbaFaculty")


@pytest.fixture(autouse=True)
def _fresh_buckets():
    site_popups.EVENTS_BUCKET.reset()
    yield
    site_popups.EVENTS_BUCKET.reset()


def event(**over):
    out = {"popupId": "partnerFeatured", "configVersion": 3, "type": "impression", "page": "/mba/cat-college-predictor"}
    out.update(over)
    return out


def test_counters_are_incremented_per_popup_day_college_and_version(api, db):
    res = api.post(EVENTS, json={"events": [
        event(), event(), event(type="click", collegeSlug="sp-jain-dubai"),
        event(popupId="lowCatGuidance", type="dismiss", configVersion=1, page="/mba/x?phone=7000000001"),
    ]})
    assert res.status_code == 200, res.text
    assert res.json() == {"accepted": 4}
    assert res.headers["cache-control"] == "private, no-store"
    assert api.post(EVENTS, json={"events": [event(type="click", collegeSlug="sp-jain-dubai")]}).status_code == 200

    day = local_date().isoformat()
    doc = db.data["mbaPopupStats"][f"partnerFeatured_{day}"]
    assert doc["popupId"] == "partnerFeatured" and doc["day"] == day
    assert doc["counts"] == {"impression": 2, "click": 2}
    assert doc["byCollege"] == {"sp-jain-dubai": {"click": 2}}
    assert doc["byVersion"] == {"3": {"impression": 2, "click": 2}}
    low = db.data["mbaPopupStats"][f"lowCatGuidance_{day}"]
    assert low["counts"] == {"dismiss": 1}
    assert "7000000001" not in repr(db.data["mbaPopupStats"])  # no page / personal data in the counters


def test_more_than_twenty_events_is_413(api, db):
    assert api.post(EVENTS, json={"events": [event()] * 21}).status_code == 413
    assert api.post(EVENTS, json={"events": [event()] * 20}).status_code == 200
    assert api.post(EVENTS, json={"events": []}).status_code == 422


@pytest.mark.parametrize("bad", [
    {"popupId": "spinWheel"}, {"type": "hover"}, {"page": "https://evil.test/x"}, {"page": "x" * 201},
    {"collegeSlug": "Not A Slug"}, {"configVersion": -1}, {"phone": "7000000001"},
])
def test_bad_events_are_422_and_nothing_counted(api, db, bad):
    res = api.post(EVENTS, json={"events": [event(), event(**bad)]})
    assert res.status_code == 422, bad
    assert not db.data.get("mbaPopupStats")


def test_events_are_rate_limited_per_ip(api, db, monkeypatch):
    monkeypatch.setattr(site_popups, "EVENTS_BUCKET", site_popups.TokenBucket(capacity=2, refill_per_second=0))
    headers = {"X-Forwarded-For": "203.0.113.7"}
    assert api.post(EVENTS, json={"events": [event()]}, headers=headers).status_code == 200
    assert api.post(EVENTS, json={"events": [event()]}, headers=headers).status_code == 200
    assert api.post(EVENTS, json={"events": [event()]}, headers=headers).status_code == 429
    other = {"X-Forwarded-For": "198.51.100.9"}
    assert api.post(EVENTS, json={"events": [event()]}, headers=other).status_code == 200


def test_admin_stats_totals_and_range_rules(api, db):
    api.post(EVENTS, json={"events": [event(), event(type="click", collegeSlug="siu-dubai")]})
    db.data["mbaPopupStats"]["partnerFeatured_2026-01-01"] = {
        "popupId": "partnerFeatured", "day": "2026-01-01", "counts": {"impression": 9}}
    today = local_date().isoformat()
    assert api.get(f"{BASE}/admin/popup-stats").status_code == 401
    app.dependency_overrides[require_admin] = lambda: FACULTY
    assert api.get(f"{BASE}/admin/popup-stats").status_code == 403
    app.dependency_overrides[require_admin] = lambda: ANALYST  # analytics may read counts too
    res = api.get(f"{BASE}/admin/popup-stats", params={"from": today, "to": today})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["from"] == today and data["to"] == today
    pf = data["popups"]["partnerFeatured"]
    assert pf["totals"]["impression"] == 1 and pf["totals"]["click"] == 1 and pf["totals"]["submit"] == 0
    assert pf["byCollege"] == {"siu-dubai": {"click": 1}} and pf["days"] == [{"day": today, "counts": pf["days"][0]["counts"]}]
    assert data["popups"]["lowCatGuidance"]["days"] == []

    app.dependency_overrides[require_admin] = lambda: SUPER
    assert api.get(f"{BASE}/admin/popup-stats", params={"from": "2026-01-01", "to": "2026-04-03"}).status_code == 422  # 93 days
    assert api.get(f"{BASE}/admin/popup-stats", params={"from": "2026-01-01", "to": "2026-04-02"}).status_code == 200  # 92 days
    assert api.get(f"{BASE}/admin/popup-stats", params={"from": "2026-02-01", "to": "2026-01-01"}).status_code == 422
    assert api.get(f"{BASE}/admin/popup-stats", params={"from": "01-01-2026"}).status_code == 422


def test_public_posts_are_never_edge_cached():
    for path in ("/api/v1/mba/public/popup-events", "/api/v1/mba/public/enquiries",
                 "/api/v1/mba/public/site-config/popups", "/api/v1/mba/admin/enquiries"):
        assert not EDGE_CACHEABLE.match(path), path  # only the route itself sets Cache-Control
