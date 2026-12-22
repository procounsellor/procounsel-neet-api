"""College / exam Q&A (api/mba/college_qna.py): auth, validation, moderation, staff answers, public views."""

from __future__ import annotations

import pytest

from api.auth import CurrentAdmin, CurrentUser, get_current_user, require_admin
from api.db.collections import WRITABLE_COLLECTIONS
from api.main import app
from api.mba import community, privacy, ugc
from api.mba.college_qna import ANSWERS, QUESTIONS

BASE = "/api/v1/mba"
SLUG = "iim-bangalore"
ALICE = CurrentUser(user_id="u-alice", phone_number="7000000001", role="mbaStudent",
                    profile={"firstName": "Asha", "lastName": "Kumar"})
BOB = CurrentUser(user_id="u-bob", phone_number="7000000002", role="user")
MODERATOR = CurrentAdmin(admin_id="mod@pc.in", email="mod@pc.in", role="mbaModerator")
READER = CurrentAdmin(admin_id="read@pc.in", email="read@pc.in", role="mbaCommunityReader")
QUESTION = "Is there a hostel for married students in the PGP programme?"
ANSWER = "Yes, there is limited married-student housing; ask the admissions office early."


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MBA_IP_HASH_SALT", "test-salt")
    monkeypatch.setattr(community, "COOLDOWN_SECONDS", 0)
    ugc.UGC_IP_BUCKET.reset()
    yield
    ugc.UGC_IP_BUCKET.reset()


def as_user(user):
    app.dependency_overrides[ugc.member] = lambda: user


def as_admin(admin):
    app.dependency_overrides[require_admin] = lambda: admin


def ask(api, user=ALICE, **body):
    as_user(user)
    return api.post(f"{BASE}/qna/questions", json={"collegeSlug": SLUG, "text": QUESTION, **body})


def answer(api, qid, user=BOB, text=ANSWER, **body):
    as_user(user)
    return api.post(f"{BASE}/qna/questions/{qid}/answers", json={"text": text, **body})


def moderate(api, kind, item_id, action="approve", reason=None):
    as_admin(MODERATOR)
    return api.post(f"{BASE}/admin/community/{kind}/{item_id}/moderate", json={"action": action, "reason": reason})


def test_collections_are_writable_and_deleted_with_my_data():
    for name in ("mbaCollegeReviews", "mbaCollegeQuestions", "mbaCollegeAnswers"):
        assert name in WRITABLE_COLLECTIONS and name in privacy.USER_COLLECTIONS


def test_ask_requires_login_and_student_account(api):
    assert api.post(f"{BASE}/qna/questions", json={"collegeSlug": SLUG, "text": QUESTION}).status_code == 401
    app.dependency_overrides[get_current_user] = lambda: CurrentUser("c1", "7000000003", "counsellor")
    assert api.post(f"{BASE}/qna/questions", json={"collegeSlug": SLUG, "text": QUESTION}).status_code == 403


@pytest.mark.parametrize("body, code", [
    ({"collegeSlug": "nowhere-business-school"}, 404),
    ({"collegeSlug": None, "examId": "not-an-exam"}, 404),
    ({"collegeSlug": None}, 422),                      # no target
    ({"examId": "cat"}, 422),                          # two targets
    ({"text": "Hostel?"}, 422),                        # too short
    ({"extra": True}, 422),
])
def test_ask_validation(api, body, code):
    assert ask(api, **body).status_code == code


def test_full_flow_public_shows_only_approved(api, db):
    qid = ask(api).json()["id"]
    assert db.data[QUESTIONS][qid]["status"] == "pending"
    assert api.get(f"{BASE}/public/colleges/{SLUG}/questions").json()["questions"] == []
    assert answer(api, qid).status_code == 404  # can't answer a question that isn't public yet
    assert api.get(f"{BASE}/public/qna/questions/{qid}").status_code == 404

    assert moderate(api, "questions", qid).status_code == 200
    good = answer(api, qid).json()["id"]
    bad = answer(api, qid, CurrentUser("u-c", "7000000004", "user"), "This college is total bakwas, skip it.").json()["id"]
    assert answer(api, qid).status_code == 409  # one answer per student per question
    as_admin(MODERATOR)
    staff = api.post(f"{BASE}/admin/community/questions/{qid}/answers",
                     json={"text": "ProCounsel note: see the official hostel page at https://www.iimb.ac.in for current rules."})
    assert staff.status_code == 201
    staff_id = next(a["id"] for a in staff.json()["answers"] if a["by"] == "staff")
    assert staff.json()["answers"][-1]["status"] == "pending"  # staff answers are moderated too

    public = api.get(f"{BASE}/public/colleges/{SLUG}/questions").json()
    assert [a["id"] for a in public["questions"][0]["answers"]] == []  # nothing approved yet

    moderate(api, "answers", good)
    moderate(api, "answers", staff_id)
    assert moderate(api, "answers", bad, "reject", "Not helpful.").status_code == 200

    res = api.get(f"{BASE}/public/colleges/{SLUG}/questions")
    assert res.status_code == 200 and res.headers["cache-control"].startswith("public")
    data = res.json()
    assert data["target"] == {"topic": "college", "id": SLUG, "name": "Indian Institute of Management Bangalore"}
    q = data["questions"][0]
    assert q["authorName"] == "Verified student"
    assert [(a["id"], a["authorName"]) for a in q["answers"]] == [(staff_id, "ProCounsel team"), (good, "Verified student")]
    flat = repr(data)
    for secret in ("u-alice", "u-bob", "7000000001", "ipHash", "userId", "adminId", "mod@pc.in", "flags", "bakwas"):
        assert secret not in flat
    assert [a["id"] for a in api.get(f"{BASE}/public/qna/questions/{qid}").json()["answers"]] == [staff_id, good]


def test_exam_questions(api):
    qid = ask(api, collegeSlug=None, examId="cat", text="How many sections are there in CAT 2026?", showInitials=True).json()["id"]
    moderate(api, "questions", qid)
    data = api.get(f"{BASE}/public/exams/cat/questions").json()
    assert data["target"]["name"] == "CAT" and data["total"] == 1
    assert data["questions"][0]["authorName"] == "A. K."
    assert api.get(f"{BASE}/public/colleges/{SLUG}/questions").json()["total"] == 0
    assert api.get(f"{BASE}/public/exams/nope/questions").status_code == 404


def test_flags_and_edit_out(api, db):
    qid = ask(api, text="Can a senior call me on 9876543210 about the hostel?").json()["id"]
    q = db.data[QUESTIONS][qid]
    assert {f["kind"] for f in q["flags"]} == {"phone", "contact"}
    assert moderate(api, "questions", qid).status_code == 409
    as_admin(MODERATOR)
    res = api.patch(f"{BASE}/admin/community/questions/{qid}", json={"redactPii": True})
    assert res.status_code == 200 and "9876543210" not in res.json()["text"]
    assert [f["kind"] for f in res.json()["flags"]] == ["contact"]  # "call me" stays a hint, not blocking
    assert moderate(api, "questions", qid).status_code == 200
    log = [e["action"] for e in db.data[QUESTIONS][qid]["moderationLog"]]
    assert log == ["submitted", "edited", "approved"]


def test_reject_needs_reason_and_student_sees_it(api):
    qid = ask(api).json()["id"]
    assert moderate(api, "questions", qid, "reject").status_code == 422
    assert moderate(api, "questions", qid, "reject", "Duplicate of an answered question.").status_code == 200
    as_user(ALICE)
    mine = api.get(f"{BASE}/me/qna").json()
    assert mine["questions"][0]["status"] == "rejected"
    assert mine["questions"][0]["rejectionReason"] == "Duplicate of an answered question."


def test_withdraw_own_only(api, db):
    qid = ask(api).json()["id"]
    as_user(BOB)
    assert api.delete(f"{BASE}/me/qna/questions/{qid}").status_code == 404
    as_user(ALICE)
    assert api.delete(f"{BASE}/me/qna/questions/{qid}").status_code == 204
    assert qid not in db.data[QUESTIONS]


def test_answer_to_withdrawn_question_cannot_be_approved(api, db):
    qid = ask(api).json()["id"]
    moderate(api, "questions", qid)
    aid = answer(api, qid).json()["id"]
    as_user(ALICE)
    api.delete(f"{BASE}/me/qna/questions/{qid}")
    assert moderate(api, "answers", aid).status_code == 409


def test_daily_limit(api):
    codes = [ask(api, text=f"{QUESTION} Variant number {n}.").status_code for n in range(6)]
    assert codes == [201] * 5 + [429]  # community.LIMITS["collegeQuestions"] = 5


def test_admin_queues(api):
    q1 = ask(api).json()["id"]
    ask(api, BOB, text="Contact me at someone@example.com for notes on the interview?")
    as_admin(READER)
    data = api.get(f"{BASE}/admin/community/questions").json()
    assert data["counts"] == {"pending": 2, "approved": 0, "rejected": 0, "flagged": 1}
    assert {q["userId"] for q in data["questions"]} == {"u-alice", "u-bob"}
    assert len(api.get(f"{BASE}/admin/community/questions?flagged=true").json()["questions"]) == 1
    assert api.post(f"{BASE}/admin/community/questions/{q1}/answers", json={"text": ANSWER}).status_code == 403
    moderate(api, "questions", q1)
    answer(api, q1)
    as_admin(READER)
    answers = api.get(f"{BASE}/admin/community/answers").json()
    assert answers["counts"]["pending"] == 1 and answers["answers"][0]["questionText"] == QUESTION
    assert answers["answers"][0]["questionStatus"] == "approved"
    detail = api.get(f"{BASE}/admin/community/questions/{q1}").json()
    assert detail["answerCounts"]["pending"] == 1 and len(detail["answers"]) == 1
    assert api.get(f"{BASE}/admin/community/answers?by=staff").json()["answers"] == []
    as_admin(CurrentAdmin("f@pc.in", "f@pc.in", "mbaFaculty"))
    assert api.get(f"{BASE}/admin/community/questions").status_code == 403
