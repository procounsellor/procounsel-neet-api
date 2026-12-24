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
    api.post("/api/v1/visits/track", json={"referrerUrl": "x" * 9999})
    assert len(next(iter(db.data["siteVisits"].values()))["referrerUrl"]) == 512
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
