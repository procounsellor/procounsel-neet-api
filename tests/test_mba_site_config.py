"""Website pop-up config (api/mba/site_popups.py): safe default, admin PUT with If-Match + history, copy rules."""

from __future__ import annotations

import pytest

from api.auth import CurrentAdmin, require_admin
from api.main import app
from api.mba import admin_roles

BASE = "/api/v1/mba"
PUBLIC = f"{BASE}/public/site-config/popups"
SUPER = CurrentAdmin(admin_id="boss@pc.in", email="boss@pc.in", role="superAdmin")
MARKETING = CurrentAdmin(admin_id="mkt@pc.in", email="mkt@pc.in", role="marketing")
FACULTY = CurrentAdmin(admin_id="fac@pc.in", email="fac@pc.in", role="mbaFaculty")
COURSE = CurrentAdmin(admin_id="course@pc.in", email="course@pc.in", role="COURSE")


def as_admin(admin: CurrentAdmin) -> None:
    app.dependency_overrides[require_admin] = lambda: admin


def body(**over):
    out = {
        "enabled": True, "thresholdPercentile": 85.5, "collegeSlugs": ["sp-jain-dubai", "siu-dubai"],
        "frequency": {"cooldownHours": 24, "maxPerSession": 1, "maxPerDays": 3}, "startDelayMs": 5000,
        "title": "Percentile lower than you hoped?", "body": "Talk to a counsellor about colleges that fit you.",
        "ctaLabel": "Get Direct Admission Guidance", "consentText": "I agree to be contacted by ProCounsel.",
        "consentVersion": "v2",
    }
    out.update(over)
    return out


def put(api, popup="lowCatGuidance", version=0, **over):
    return api.put(f"{BASE}/admin/site-config/popups/{popup}", json=body(**over), headers={"If-Match": str(version)})


def test_default_config_is_disabled_and_edge_cached(api):
    res = api.get(PUBLIC)
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["version"] == 0
    assert set(data["popups"]) == {"partnerFeatured", "lowCatGuidance"}
    assert all(p["enabled"] is False and p["version"] == 0 for p in data["popups"].values())
    assert data["popups"]["partnerFeatured"]["collegeSlugs"] == ["sp-jain-dubai", "siu-dubai"]
    assert data["popups"]["partnerFeatured"]["thresholdPercentile"] is None
    assert "max-age=300" in res.headers["cache-control"] and "public" in res.headers["cache-control"]
    assert "updatedBy" not in data["popups"]["lowCatGuidance"]  # admin metadata stays private


def test_put_happy_path_bumps_version_and_writes_history(api, db):
    as_admin(MARKETING)
    res = put(api)
    assert res.status_code == 200, res.text
    out = res.json()
    assert out["version"] == 1 and out["enabled"] is True and out["thresholdPercentile"] == 85.5
    assert out["updatedBy"] == "mkt@pc.in" and res.headers["etag"] == '"1"'
    stored = db.data["mbaSiteConfig"]["lowCatGuidance"]
    assert stored["version"] == 1 and stored["title"] == "Percentile lower than you hoped?"
    (entry,) = db.data["mbaSiteConfigHistory"].values()
    assert entry["popupId"] == "lowCatGuidance" and entry["version"] == 1 and entry["before"] is None
    assert entry["changedBy"] == "mkt@pc.in" and entry["role"] == "marketing"
    assert "enabled" in entry["changedFields"] and entry["after"]["consentVersion"] == "v2"

    again = put(api, version=1, enabled=False)
    assert again.status_code == 200 and again.json()["version"] == 2
    entries = sorted(db.data["mbaSiteConfigHistory"].values(), key=lambda e: e["version"])
    assert entries[1]["changedFields"] == ["enabled"] and entries[1]["before"]["enabled"] is True

    public = api.get(PUBLIC).json()
    assert public["popups"]["lowCatGuidance"]["version"] == 2 and public["version"] == 2

    hist = api.get(f"{BASE}/admin/site-config/popups/history", params={"popupId": "lowCatGuidance", "limit": 1})
    assert hist.status_code == 200 and [e["version"] for e in hist.json()["entries"]] == [2]
    assert hist.headers["cache-control"] == "private, no-store"
    assert api.get(f"{BASE}/admin/site-config/popups/history", params={"limit": 101}).status_code == 422


def test_same_content_writes_nothing(api, db):
    as_admin(SUPER)
    assert put(api).status_code == 200
    res = put(api, version=1)
    assert res.status_code == 200 and res.json()["version"] == 1
    assert len(db.data["mbaSiteConfigHistory"]) == 1


def test_stale_or_missing_version(api, db):
    as_admin(SUPER)
    assert put(api).status_code == 200
    stale = put(api, version=0, enabled=False)
    assert stale.status_code == 409 and stale.json()["detail"]["currentVersion"] == 1
    assert db.data["mbaSiteConfig"]["lowCatGuidance"]["enabled"] is True
    assert api.put(f"{BASE}/admin/site-config/popups/lowCatGuidance", json=body()).status_code == 428
    assert api.put(f"{BASE}/admin/site-config/popups/lowCatGuidance", json=body(),
                   headers={"If-Match": 'W/"1"'}).status_code == 200  # the ETag form is accepted too
    assert api.put(f"{BASE}/admin/site-config/popups/lowCatGuidance", json=body(),
                   headers={"If-Match": "abc"}).status_code == 400


def test_auth_and_capability(api, monkeypatch):
    assert put(api).status_code == 401  # no token
    assert api.get(f"{BASE}/admin/site-config/popups/history").status_code == 401
    as_admin(FACULTY)
    assert put(api).status_code == 403
    assert api.get(f"{BASE}/admin/site-config/popups").status_code == 403
    as_admin(COURSE)  # the MBA base roles do not get growth by default (enquiries carry phone numbers)
    assert put(api).status_code == 403
    monkeypatch.setenv("MBA_ADMIN_ROLES_GROWTH", "marketing,COURSE")
    assert put(api).status_code == 200


def test_growth_capability_listed():
    assert "growth" in admin_roles.CAPABILITIES
    assert admin_roles.capabilities_of("marketing") == ["growth"]
    assert "growth" in admin_roles.capabilities_of("superAdmin")
    assert "growth" not in admin_roles.capabilities_of("COURSE")


@pytest.mark.parametrize("field", ["title", "body", "ctaLabel", "consentText"])
@pytest.mark.parametrize("phrase", ["Guaranteed seat", "assured admission", "Confirm seat now", "100 % placement",
                                    "management quota", "Bypass CAT", "backdoor", "without merit", "without CAT",
                                    "donation", "We guarantee"])
def test_banned_phrases_rejected_in_every_copy_field(api, field, phrase):
    as_admin(SUPER)
    res = put(api, **{field: f"{phrase}!"[:40]})
    assert res.status_code == 422, (field, phrase)


def test_owner_cta_and_ordinary_words_are_allowed(api):
    as_admin(SUPER)
    res = put(api, ctaLabel="Get Direct Admission Guidance",
              body="Admission depends on each college's process. Students without category certificates can apply.")
    assert res.status_code == 200, res.text


@pytest.mark.parametrize("value,ok", [(0, True), (100, True), (99.99, True), (100.01, False), (-0.01, False)])
def test_threshold_boundaries(api, value, ok):
    as_admin(SUPER)
    assert (put(api, thresholdPercentile=value).status_code == 200) is ok


def test_threshold_required_for_low_cat_and_ignored_for_partner(api, db):
    as_admin(SUPER)
    assert put(api, thresholdPercentile=None).status_code == 422
    res = put(api, popup="partnerFeatured", thresholdPercentile=50, collegeSlugs=None)
    assert res.status_code == 200
    assert res.json()["thresholdPercentile"] is None
    assert res.json()["collegeSlugs"] == ["sp-jain-dubai", "siu-dubai"]


@pytest.mark.parametrize("over", [
    {"collegeSlugs": ["SP Jain"]}, {"collegeSlugs": ["a-b"] * 2}, {"collegeSlugs": [f"c-{i}" for i in range(11)]},
    {"frequency": {"cooldownHours": 721, "maxPerSession": 1, "maxPerDays": 3}},
    {"frequency": {"cooldownHours": 1, "maxPerSession": 6, "maxPerDays": 3}},
    {"frequency": {"cooldownHours": 1, "maxPerSession": 1, "maxPerDays": 31}},
    {"startDelayMs": 60001}, {"title": "x" * 81}, {"body": "x" * 401}, {"ctaLabel": "x" * 41},
    {"consentText": "x" * 401}, {"consentVersion": "v" * 21}, {"extra": 1}, {"popupId": "x"},
])
def test_invalid_bodies(api, over):
    as_admin(SUPER)
    assert put(api, **over).status_code == 422


def test_unknown_popup_id(api):
    as_admin(SUPER)
    assert put(api, popup="spinWheel").status_code == 422
