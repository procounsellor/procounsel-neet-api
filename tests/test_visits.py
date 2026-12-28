from __future__ import annotations

import time

import pytest

from api import visits
from api.auth import CurrentAdmin
from api.auth.deps import require_admin
from api.main import app
from scripts.visits.import_neon import convert, hourly

NOW = int(time.time() * 1000)


@pytest.fixture(autouse=True)
def _reset():
    visits.TRACK_BUCKET.reset()


def sign_in(role):
    app.dependency_overrides[require_admin] = lambda: CurrentAdmin("a@x", "a@x", role)


def test_track_then_dashboard(api, db):
    google = {"source": "google", "referrerUrl": "https://www.google.com/", "landingPage": "/clat-cutoff"}
    for body in (google, google, {"utmCampaign": "nov", "utmSource": "ig", "utmMedium": "story"}):
        assert api.post("/api/v1/visits/track", json=body).json() == {"ok": True}
    assert len(db.data["siteVisits"]) == 3 and sum(h["total"] for h in db.data["siteVisitHours"].values()) == 3

    sign_in("marketing")
    data = api.get("/api/v1/visits/referrers?period=7d").json()
    assert data["total"] == 3 and data["period"] == "7d"
    assert data["sources"] == [{"source": "google", "count": 2, "percentage": 66.7},
                               {"source": "direct", "count": 1, "percentage": 33.3}]
    assert data["landingPages"][0] == {"page": "/clat-cutoff", "count": 2, "percentage": 66.7, "topSource": "google"}
    assert data["referrerUrls"] == [{"url": "https://www.google.com/", "source": "google", "count": 2, "percentage": 66.7}]
    assert data["utmCampaigns"] == [{"campaign": "nov", "source": "ig", "medium": "story", "count": 1, "percentage": 33.3}]
    assert len(data["recent"]) == 3 and data["recent"][0]["timestamp"] >= data["recent"][-1]["timestamp"]


def test_dashboard_needs_an_allowed_admin(api):
    assert api.get("/api/v1/visits/referrers").status_code == 401
    sign_in("caller")
    assert api.get("/api/v1/visits/referrers").status_code == 403
    sign_in("superAdmin")
    assert api.get("/api/v1/visits/referrers?date=2026-13-45").status_code == 400
    assert api.get("/api/v1/visits/referrers?period=1y").status_code == 422


def test_long_values_are_cut_and_floods_stopped(api, db):
    api.post("/api/v1/visits/track", json={"referrerUrl": "https://x.com/" + "x" * 3000})
    assert len(next(iter(db.data["siteVisits"].values()))["referrerUrl"]) == 512
    assert api.post("/api/v1/visits/track", json={"referrerUrl": "x" * 9999}).status_code == 422
    assert 429 in {api.post("/api/v1/visits/track", json={}).status_code for _ in range(30)}


def test_neon_history_and_live_visits_add_up_and_reimport_is_safe(api, db):
    row = {"id": 7, "source": "bing", "referrer_url": "", "landing_page": "/", "utm_source": "", "utm_medium": "",
           "utm_campaign": "", "created_at": str(NOW)}
    api.post("/api/v1/visits/track", json={"source": "bing"})
    for _ in range(2):
        for doc_id, data in hourly([convert(row), convert({**row, "id": 8})]).items():
            db.data["siteVisitHours"][doc_id] = data
    sign_in("superAdmin")
    assert api.get("/api/v1/visits/referrers").json()["sources"] == [{"source": "bing", "count": 3, "percentage": 100.0}]


def test_one_utc_day(api, db):
    db.data["siteVisitHours"] = {}
    for at in ("2026-07-16T23:59:59", "2026-07-17T00:00:00", "2026-07-17T23:59:59", "2026-07-18T00:00:00"):
        ms = int(visits.datetime.fromisoformat(at + "+00:00").timestamp() * 1000)
        visits.record_visit(visits_db(), visits.clean({}), ms)
    sign_in("superAdmin")
    data = api.get("/api/v1/visits/referrers?date=2026-07-17").json()
    assert data["total"] == 2 and len(data["recent"]) == 2


def visits_db():
    from api.db import get_db
    return app.dependency_overrides[get_db]()


def test_unsafe_or_unknown_values_are_not_stored(api, db):
    body = {"source": "<script>", "referrerUrl": "javascript:alert(1)", "landingPage": "evil"}
    assert api.post("/api/v1/visits/track", json=body).json() == {"ok": True}
    stored = next(iter(db.data["siteVisits"].values()))
    assert (stored["source"], stored["referrerUrl"], stored["landingPage"]) == ("referral", "", "/")
    assert api.post("/api/v1/visits/track", json={"source": " Google "}).status_code == 200
    assert {v["source"] for v in db.data["siteVisits"].values()} == {"referral", "google"}


def test_old_unsafe_links_are_not_shown_to_admins(api, db):
    hour = visits.hour_of(NOW)
    key, text = visits.combo_key({**visits.clean({}), "referrerUrl": "javascript:alert(1)"})
    db.data.setdefault("siteVisitHours", {})["old"] = {"hour": hour, "total": 1, "combos": {key: {"k": text, "n": 1}}}
    db.data.setdefault("siteVisits", {})["old"] = {**visits.clean({}), "referrerUrl": "javascript:alert(1)", "createdAt": NOW}
    sign_in("superAdmin")
    data = api.get("/api/v1/visits/referrers").json()
    assert data["total"] == 1 and data["referrerUrls"] == [] and data["recent"][0]["referrerUrl"] == ""


def test_an_hour_is_spread_over_shards_and_still_adds_up(api, db):
    for i in range(40):
        visits.record_visit(visits_db(), visits.clean({"landingPage": f"/page-{i}"}), NOW)
    docs = db.data["siteVisitHours"]
    assert len(docs) > 8 and all(d["hour"] == visits.hour_of(NOW) for d in docs.values())
    assert sum(d["total"] for d in docs.values()) == 40
    sign_in("superAdmin")
    assert api.get("/api/v1/visits/referrers").json()["total"] == 40


def test_a_failed_hour_update_keeps_the_visit_and_never_fails_the_page(api, db, monkeypatch):
    class Broken:
        def set(self, *a, **k): pass
        def commit(self, *a, **k): raise RuntimeError("contention")

    monkeypatch.setattr(type(visits_db()), "batch", lambda self: Broken())
    assert api.post("/api/v1/visits/track", json={"source": "bing"}).json() == {"ok": True}
    assert [v["source"] for v in db.data["siteVisits"].values()] == ["bing"]
