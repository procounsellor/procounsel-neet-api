"""Pop-up enquiries with recorded consent (api/mba/enquiries.py): validation, consent proof, CRM hand-off, admin list."""

from __future__ import annotations

import hashlib

import pytest

from api.auth import CurrentAdmin, require_admin
from api.main import app
from api.mba import enquiries, lead_capture, site_popups
from api.mba.store import local_date

BASE = "/api/v1/mba"
URL = f"{BASE}/public/enquiries"
SUPER = CurrentAdmin(admin_id="boss@pc.in", email="boss@pc.in", role="superAdmin")
ANALYST = CurrentAdmin(admin_id="an@pc.in", email="an@pc.in", role="mbaAnalyst")
IP = "203.0.113.7"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    for bucket in (enquiries.ENQUIRY_IP_BUCKET, enquiries.ENQUIRY_PHONE_BUCKET):
        bucket.reset()
    monkeypatch.setenv("MBA_IP_HASH_SALT", "test-salt")
    yield
    for bucket in (enquiries.ENQUIRY_IP_BUCKET, enquiries.ENQUIRY_PHONE_BUCKET):
        bucket.reset()


@pytest.fixture
def leads(monkeypatch):
    calls = []
    monkeypatch.setattr(lead_capture, "send_to_leads", lambda body: calls.append(body) or True)
    return calls


def enquiry(**over):
    default = site_popups.DEFAULTS["lowCatGuidance"]
    out = {"name": " Test  Student ", "phone": "+91 70000 00001", "email": "Test@Example.com", "popupId": "lowCatGuidance",
           "collegeSlugs": ["sp-jain-dubai", "siu-dubai"], "percentile": 72.456, "page": "/mba/cat-college-predictor",
           "utm": {"utm_source": "google", "utm_campaign": "cat-2026"}, "consentGiven": True,
           "consentText": default["consentText"], "consentVersion": default["consentVersion"]}
    out.update(over)
    return out


def post(api, **over):
    return api.post(URL, json=enquiry(**over), headers={"X-Forwarded-For": f"{IP}, 10.0.0.1", "User-Agent": "TestAgent/1.0"})


def test_success_stores_consent_proof_with_hashed_ip_and_calls_leads(api, db, leads):
    res = post(api)
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "received"
    assert res.headers["cache-control"] == "private, no-store"
    (doc_id, doc), = db.data["mbaEnquiries"].items()
    assert res.json()["id"] == doc_id
    assert doc["name"] == "Test Student" and doc["phone"] == "7000000001" and doc["email"] == "test@example.com"
    assert doc["percentile"] == 72.46 and doc["status"] == "new" and doc["popupId"] == "lowCatGuidance"
    assert doc["day"] == local_date().isoformat() and doc["configVersion"] == 0
    consent = doc["consent"]
    assert consent["given"] is True and consent["version"] == "v1"
    assert consent["text"] == site_popups.DEFAULTS["lowCatGuidance"]["consentText"]
    assert consent["ipHash"] == hashlib.sha256(f"test-salt:{IP}".encode()).hexdigest()
    assert consent["userAgent"] == "TestAgent/1.0" and consent["at"]
    assert IP not in repr(db.data)  # the raw IP is never stored
    assert doc["leadSent"] is True

    (lead,) = leads
    assert lead["source"] == "mba_popup" and lead["phoneNumber"] == "7000000001" and lead["firstName"] == "Test"
    assert "Low CAT percentile guidance" in lead["remarks"] and "sp-jain-dubai, siu-dubai" in lead["remarks"]
    assert "72.46" in lead["remarks"]

    stats = db.data["mbaPopupStats"][f"lowCatGuidance_{local_date().isoformat()}"]
    assert stats["counts"] == {"submit": 1} and stats["byCollege"]["siu-dubai"] == {"submit": 1}


def test_crm_failure_still_succeeds(api, db, monkeypatch):
    def broken(body):
        raise RuntimeError("CRM down")

    monkeypatch.setattr(lead_capture, "send_to_leads", broken)
    res = post(api)
    assert res.status_code == 200, res.text
    (doc,) = db.data["mbaEnquiries"].values()
    assert doc["leadSent"] is False

    monkeypatch.setattr(lead_capture, "send_to_leads", lambda body: False)
    assert post(api, phone="7000000002").status_code == 200


def test_consent_must_be_given(api, db, leads):
    assert post(api, consentGiven=False).status_code == 422
    assert not db.data.get("mbaEnquiries") and not leads


def test_consent_must_match_the_active_config(api, db, leads):
    assert post(api, consentText="I agree to anything.").status_code == 422
    assert post(api, consentVersion="v0").status_code == 422
    # after an admin publishes new consent copy, only the new text is accepted
    db.data.setdefault("mbaSiteConfig", {})["lowCatGuidance"] = {
        **site_popups.DEFAULTS["lowCatGuidance"], "consentText": "New consent copy.", "consentVersion": "v2",
        "version": 4, "enabled": True}
    assert post(api).status_code == 422
    res = post(api, consentText="New consent copy.", consentVersion="v2")
    assert res.status_code == 200
    (doc,) = db.data["mbaEnquiries"].values()
    assert doc["configVersion"] == 4 and doc["consent"]["version"] == "v2" and len(leads) == 1


@pytest.mark.parametrize("phone", ["12345", "5000000001", "+1 7000000001", "70000000011", "917000000001", "abcdefghij"])
def test_bad_phone_is_422(api, db, phone):
    assert post(api, phone=phone).status_code == 422


@pytest.mark.parametrize("over", [
    {"name": ""}, {"name": "x" * 81}, {"email": "not-an-email"}, {"popupId": "spinWheel"},
    {"collegeSlugs": [f"c-{i}" for i in range(11)]}, {"collegeSlugs": ["Bad Slug"]}, {"percentile": 100.5},
    {"percentile": -1}, {"page": "x" * 201}, {"page": "no-slash"}, {"utm": {f"k{i}": "v" for i in range(6)}},
    {"utm": {"utm_source": "x" * 101}}, {"extra": "field"},
])
def test_invalid_bodies_are_422(api, db, over):
    assert post(api, **over).status_code == 422


def test_rate_limited_per_phone_and_per_ip(api, db, leads, monkeypatch):
    monkeypatch.setattr(enquiries, "ENQUIRY_PHONE_BUCKET", enquiries.TokenBucket(capacity=1, refill_per_second=0))
    assert post(api).status_code == 200
    assert post(api, phone="7000000001").status_code == 429
    monkeypatch.setattr(enquiries, "ENQUIRY_IP_BUCKET", enquiries.TokenBucket(capacity=1, refill_per_second=0))
    assert post(api, phone="7000000002").status_code == 200
    assert post(api, phone="7000000003").status_code == 429


def test_admin_list_needs_growth_and_filters(api, db, leads):
    assert post(api).status_code == 200
    assert post(api, phone="7000000002", popupId="partnerFeatured",
                consentText=site_popups.DEFAULTS["partnerFeatured"]["consentText"]).status_code == 200
    url = f"{BASE}/admin/enquiries"
    assert api.get(url).status_code == 401
    app.dependency_overrides[require_admin] = lambda: ANALYST  # analytics alone never sees phone numbers
    assert api.get(url).status_code == 403
    app.dependency_overrides[require_admin] = lambda: SUPER
    res = api.get(url)
    assert res.status_code == 200, res.text
    assert res.headers["cache-control"] == "private, no-store"
    assert {e["phone"] for e in res.json()["enquiries"]} == {"7000000001", "7000000002"}
    only = api.get(url, params={"popupId": "partnerFeatured"}).json()["enquiries"]
    assert [e["phone"] for e in only] == ["7000000002"] and only[0]["consent"]["ipHash"]
    capped = api.get(url, params={"limit": 1}).json()
    assert len(capped["enquiries"]) == 1 and capped["truncated"] is True
    assert api.get(url, params={"from": "2026-01-01", "to": "2026-06-01"}).status_code == 422


def test_without_salt_no_ip_hash_is_saved(api, db, leads, monkeypatch):
    monkeypatch.delenv("MBA_IP_HASH_SALT")
    assert post(api).status_code == 200
    (doc,) = db.data["mbaEnquiries"].values()
    assert doc["consent"]["ipHash"] is None and IP not in repr(doc)
