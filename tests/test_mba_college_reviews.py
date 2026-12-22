"""College reviews (api/mba/college_reviews.py, api/mba/ugc.py): auth, validation, PII flags, moderation, public views."""

from __future__ import annotations

import pytest

from api.auth import CurrentAdmin, CurrentUser, get_current_user, require_admin
from api.main import app
from api.mba import community, ugc
from api.mba.college_reviews import REVIEWS, review_id
from api.mba.store import local_date

BASE = "/api/v1/mba"
SLUG = "iim-ahmedabad"  # in data/mba/predictor-roster.json and data/mba/programs/
ALICE = CurrentUser(user_id="u-alice", phone_number="7000000001", role="mbaStudent",
                    profile={"firstName": "Asha", "lastName": "Kumar", "email": "asha@example.com"})
BOB = CurrentUser(user_id="u-bob", phone_number="7000000002", role="user", profile={"firstName": "Bala"})
MODERATOR = CurrentAdmin(admin_id="mod@pc.in", email="mod@pc.in", role="mbaModerator")
READER = CurrentAdmin(admin_id="read@pc.in", email="read@pc.in", role="mbaCommunityReader")
TEXT = ("The two years were demanding but rewarding. Faculty are approachable and the case method builds real "
        "confidence. Placements were strong for consulting and finance roles in my batch.")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MBA_IP_HASH_SALT", "test-salt")
    monkeypatch.setattr(community, "COOLDOWN_SECONDS", 0)
    ugc.UGC_IP_BUCKET.reset()
    yield
    ugc.UGC_IP_BUCKET.reset()


def as_user(user: CurrentUser) -> None:
    app.dependency_overrides[ugc.member] = lambda: user


def as_admin(admin: CurrentAdmin) -> None:
    app.dependency_overrides[require_admin] = lambda: admin


def review(**over):
    body = {"collegeSlug": SLUG, "programme": "PGP", "batch": "2022-24", "graduationYear": local_date().year - 1,
            "relationship": "alumnus",
            "ratings": {"overall": 4, "placements": 5, "faculty": 4, "infrastructure": 3, "hostel": None, "roi": 4},
            "title": "Rigorous programme, great peers", "text": TEXT, "pros": "Peers", "cons": "Fees",
            "consentToPublish": True}
    body.update(over)
    return body


def submit(api, user=ALICE, **over):
    as_user(user)
    return api.post(f"{BASE}/reviews", json=review(**over))


def approve(api, rid, action="approve", reason=None):
    as_admin(MODERATOR)
    return api.post(f"{BASE}/admin/community/reviews/{rid}/moderate", json={"action": action, "reason": reason})


# ---------------------------------------------------------------- auth
def test_submit_requires_login(api):
    assert api.post(f"{BASE}/reviews", json=review()).status_code == 401


def test_counsellor_accounts_cannot_review(api):
    app.dependency_overrides[get_current_user] = lambda: CurrentUser("c1", "7000000003", "counsellor")
    assert api.post(f"{BASE}/reviews", json=review()).status_code == 403


def test_user_role_can_review(api):
    assert submit(api, BOB).status_code == 201


# ---------------------------------------------------------------- validation
def test_submit_saves_pending_without_phone_or_email(api, db):
    res = submit(api)
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["status"] == "pending" and body["publicName"] == "Verified student"
    stored = db.data[REVIEWS][review_id("u-alice", SLUG)]
    assert stored["userId"] == "u-alice" and stored["consent"]["given"] is True
    assert stored["ipHash"] and len(stored["ipHash"]) == 64  # salted hash, never the raw IP
    flat = repr(stored)
    assert "7000000001" not in flat and "asha@example.com" not in flat
    assert "testclient" not in flat  # TestClient's client host: the raw IP is never stored


@pytest.mark.parametrize("over, fragment", [
    ({"collegeSlug": "not-a-college"}, None),
    ({"consentToPublish": False}, "consent"),
    ({"text": "Too short."}, "text"),
    ({"title": "Short"}, "title"),
    ({"ratings": {"overall": 6, "placements": 5, "faculty": 4, "infrastructure": 3, "roi": 4}}, "overall"),
    ({"ratings": {"overall": 4, "placements": 5, "faculty": 4, "infrastructure": 3}}, "roi"),
    ({"relationship": "alumnus", "graduationYear": local_date().year + 2}, "alumnus"),
    ({"relationship": "current_student", "graduationYear": local_date().year - 2}, "current student"),
    ({"batch": "last year"}, "batch"),
    ({"unknown": 1}, "unknown"),
])
def test_validation(api, over, fragment):
    res = submit(api, **over)
    if over.get("collegeSlug"):
        assert res.status_code == 404
    else:
        assert res.status_code == 422, res.text
        assert fragment in res.text


def test_one_review_per_user_per_college(api):
    assert submit(api).status_code == 201
    assert submit(api).status_code == 409
    assert submit(api, BOB).status_code == 201  # another student may review the same college


def test_resubmit_after_rejection(api, db):
    rid = submit(api).json()["id"]
    approve(api, rid, "reject", "Please describe your own experience.")
    res = submit(api, title="My honest second attempt")
    assert res.status_code == 201 and res.json()["status"] == "pending"
    log = db.data[REVIEWS][rid]["moderationLog"]
    assert [e["action"] for e in log] == ["submitted", "rejected", "resubmitted"]


def test_daily_rate_limit(api, db):
    slugs = ["iim-bangalore", "iim-calcutta", "iim-lucknow", "iim-kozhikode"]
    codes = [submit(api, collegeSlug=s).status_code for s in slugs]
    assert codes == [201, 201, 201, 429]  # community.LIMITS["reviews"] = 3 per India-time day


def test_ip_rate_limit(api):
    ugc.UGC_IP_BUCKET.capacity = 2
    try:
        assert submit(api).status_code == 201
        assert submit(api, BOB).status_code == 201
        res = submit(api, CurrentUser("u-c", "7000000004", "user"))
        assert res.status_code == 429 and "network" in res.json()["detail"]
    finally:
        ugc.UGC_IP_BUCKET.capacity = 10.0


# ---------------------------------------------------------------- PII flags
def test_pii_and_profanity_are_flagged(api, db):
    text = TEXT + " Call me on 98765 43210 or write to someone@gmail.com, see www.example.com. Total bakwas mc."
    res = submit(api, text=text, pros="DM me on WhatsApp")
    assert res.status_code == 201
    flags = db.data[REVIEWS][res.json()["id"]]["flags"]
    kinds = {(f["kind"], f["field"]) for f in flags}
    assert {("phone", "text"), ("email", "text"), ("url", "text"), ("contact", "pros")} <= kinds
    assert not any(f["kind"] == "url" and "gmail" in f["match"] for f in flags)  # the e-mail's domain is not a link
    assert any(f["kind"] == "phone" and f["match"] == "98765 43210" for f in flags)


def test_scan_ignores_clean_text():
    assert ugc.scan({"text": TEXT, "title": "Placements 2024: median 32 LPA"}) == []


def test_cannot_approve_with_phone_until_edited_out(api, db):
    rid = submit(api, text=TEXT + " My number is +91 98765 43210.").json()["id"]
    res = approve(api, rid)
    assert res.status_code == 409 and "phone" in res.json()["detail"]
    res = api.patch(f"{BASE}/admin/community/reviews/{rid}", json={"redactPii": True, "note": "phone removed"})
    assert res.status_code == 200, res.text
    assert "98765" not in res.json()["text"] and "[removed]" in res.json()["text"]
    assert res.json()["flags"] == []
    entry = res.json()["moderationLog"][-1]
    assert entry["action"] == "edited" and entry["by"] == "mod@pc.in" and entry["fields"] == ["text"]
    assert "98765" not in repr(db.data[REVIEWS][rid])  # the log keeps which field changed, not the removed text
    assert approve(api, rid).status_code == 200


def test_moderator_can_rewrite_a_field(api):
    rid = submit(api).json()["id"]
    as_admin(MODERATOR)
    res = api.patch(f"{BASE}/admin/community/reviews/{rid}", json={"pros": "Peers and alumni network"})
    assert res.status_code == 200 and res.json()["pros"] == "Peers and alumni network"
    assert api.patch(f"{BASE}/admin/community/reviews/{rid}", json={"title": ""}).status_code == 422


# ---------------------------------------------------------------- moderation + public view
def test_public_hides_pending_and_rejected_and_never_leaks_identity(api):
    rid = submit(api).json()["id"]
    submit(api, BOB)
    public = api.get(f"{BASE}/public/colleges/{SLUG}/reviews").json()
    assert public["aggregate"] == {"count": 0, "averages": None, "hostelCount": 0,
                                   "distribution": {"1": 0, "2": 0, "3": 0, "4": 0, "5": 0}}
    assert public["reviews"] == []

    assert approve(api, rid).status_code == 200
    bob_id = review_id("u-bob", SLUG)
    res = approve(api, bob_id, "reject")
    assert res.status_code == 422  # a reason is required
    assert approve(api, bob_id, "reject", "Not about this college.").status_code == 200

    res = api.get(f"{BASE}/public/colleges/{SLUG}/reviews")
    assert res.status_code == 200 and res.headers["cache-control"].startswith("public")
    data = res.json()
    assert data["total"] == 1 and [r["id"] for r in data["reviews"]] == [rid]
    shown = data["reviews"][0]
    assert shown["authorName"] == "Verified student"
    flat = repr(data)
    for secret in ("u-alice", "7000000001", "asha@example.com", "ipHash", "userId", "flags", "moderationLog"):
        assert secret not in flat


def test_initials_only_when_opted_in(api):
    rid = submit(api, showInitials=True).json()["id"]
    approve(api, rid)
    shown = api.get(f"{BASE}/public/colleges/{SLUG}/reviews").json()["reviews"][0]
    assert shown["authorName"] == "A. K."


def test_aggregate_averages(api):
    a = submit(api, ratings={"overall": 5, "placements": 5, "faculty": 4, "infrastructure": 4, "hostel": 3, "roi": 5}).json()["id"]
    b = submit(api, BOB, ratings={"overall": 3, "placements": 4, "faculty": 3, "infrastructure": 2, "hostel": None, "roi": 2}).json()["id"]
    approve(api, a)
    approve(api, b)
    agg = api.get(f"{BASE}/public/colleges/{SLUG}/reviews").json()["aggregate"]
    assert agg["count"] == 2 and agg["hostelCount"] == 1
    assert agg["averages"] == {"overall": 4.0, "placements": 4.5, "faculty": 3.5, "infrastructure": 3.0, "hostel": 3.0, "roi": 3.5}
    assert agg["distribution"]["5"] == 1 and agg["distribution"]["3"] == 1


def test_public_unknown_college_is_404(api):
    assert api.get(f"{BASE}/public/colleges/nowhere-business-school/reviews").status_code == 404


def test_student_sees_own_status_and_reason_and_can_withdraw(api, db):
    rid = submit(api).json()["id"]
    approve(api, rid, "reject", "Too promotional.")
    as_user(ALICE)
    mine = api.get(f"{BASE}/me/reviews").json()
    assert mine["reviews"][0]["status"] == "rejected" and mine["reviews"][0]["rejectionReason"] == "Too promotional."
    assert api.delete(f"{BASE}/me/reviews/{SLUG}").status_code == 204
    assert rid not in db.data[REVIEWS]
    assert api.delete(f"{BASE}/me/reviews/{SLUG}").status_code == 404


# ---------------------------------------------------------------- admin
def test_admin_queue_filters_and_counts(api):
    submit(api, text=TEXT + " mail me at x@y.com")
    clean = submit(api, BOB).json()["id"]
    approve(api, clean)
    as_admin(READER)
    res = api.get(f"{BASE}/admin/community/reviews")
    assert res.status_code == 200 and res.headers["cache-control"] == "private, no-store"
    data = res.json()
    assert data["counts"] == {"pending": 1, "approved": 1, "rejected": 0, "flagged": 1}
    assert len(data["reviews"]) == 1 and data["reviews"][0]["userId"] == "u-alice"
    assert data["reviews"][0]["flags"][0]["kind"] == "email"
    assert len(api.get(f"{BASE}/admin/community/reviews?status=all&flagged=false").json()["reviews"]) == 1
    assert api.get(f"{BASE}/admin/community/reviews?collegeSlug=iim-bangalore&status=all").json()["reviews"] == []
    detail = api.get(f"{BASE}/admin/community/reviews/{clean}").json()
    assert [e["action"] for e in detail["moderationLog"]] == ["submitted", "approved"]
    assert detail["moderationLog"][-1]["by"] == "mod@pc.in" and detail["moderationLog"][-1]["role"] == "mbaModerator"


def test_reader_cannot_moderate_and_others_get_403(api):
    rid = submit(api).json()["id"]
    as_admin(READER)
    assert api.post(f"{BASE}/admin/community/reviews/{rid}/moderate", json={"action": "approve"}).status_code == 403
    as_admin(CurrentAdmin("m@pc.in", "m@pc.in", "marketing"))
    assert api.get(f"{BASE}/admin/community/reviews").status_code == 403
    as_admin(CurrentAdmin("c@pc.in", "c@pc.in", "COURSE"))  # base content role: not community (least privilege)
    assert api.get(f"{BASE}/admin/community/reviews").status_code == 403
    as_admin(CurrentAdmin("s@pc.in", "s@pc.in", "superAdmin"))
    assert api.get(f"{BASE}/admin/community/reviews").status_code == 200


def test_admin_requires_login(api):
    assert api.get(f"{BASE}/admin/community/reviews").status_code == 401
