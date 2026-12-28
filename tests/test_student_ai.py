from __future__ import annotations

import pytest

from api import student_ai
from api.auth import CurrentUser
from api.main import app

PROFILE = {"studyLevel": "Masters", "fieldOfStudy": "Data science", "currentQualification": "B.Tech", "score": "8.1",
           "scoreScale": "CGPA out of 10", "backlogs": 0, "englishTest": "IELTS", "englishScore": "7",
           "annualBudget": "INR 25-40 lakh per year", "intake": "September 2027",
           "preferredCountries": ["Ireland", "Ireland", "Germany"], "workExperienceYears": 1.5}
ANSWER = {"question": "I like puzzles", "category": "Analytical", "answer": "Agree", "score": 4}


@pytest.fixture(autouse=True)
def _ready(monkeypatch, db):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    student_ai.MATCHER_BUCKET.reset()
    student_ai.ASSESS_BUCKET.reset()
    sign_in("u1")


def sign_in(user_id):
    app.dependency_overrides[student_ai.ai_user] = lambda: CurrentUser(user_id, "7000000001", "user")


def test_matcher(api, monkeypatch):
    seen = {}
    monkeypatch.setattr(student_ai, "call_matcher", lambda p: seen.update(p) or {"readinessScore": 70})
    reply = api.post("/api/v1/study-abroad/predict", json=PROFILE)
    assert reply.status_code == 200 and reply.json()["readinessScore"] == 70 and reply.json()["generatedAt"]
    assert seen["preferredCountries"] == ["Ireland", "Germany"] and seen["score"] == "8.1"


@pytest.mark.parametrize("change", [{"studyLevel": "x"}, {"preferredCountries": []}, {"backlogs": 31}, {"score": " "}])
def test_matcher_rejects(api, change):
    assert api.post("/api/v1/study-abroad/predict", json={**PROFILE, **change}).status_code == 422


def test_matcher_limit_and_failures(api, monkeypatch):
    def broken(_):
        raise ValueError("secret detail")
    monkeypatch.setattr(student_ai, "call_matcher", broken)
    reply = api.post("/api/v1/study-abroad/predict", json=PROFILE)
    assert reply.status_code == 502 and "secret" not in reply.text
    assert 429 in {api.post("/api/v1/study-abroad/predict", json=PROFILE).status_code for _ in range(9)}
    monkeypatch.delenv("OPENAI_API_KEY")
    student_ai.MATCHER_BUCKET.reset()
    assert api.post("/api/v1/study-abroad/predict", json=PROFILE).status_code == 503


def test_assessment(api, monkeypatch):
    prompts = []
    monkeypatch.setattr(student_ai, "call_assessment", lambda p: prompts.append(p) or {"topCareers": []})
    body = {"name": " Asha ", "answers": [ANSWER, {**ANSWER, "score": 5}]}
    assert api.post("/api/v1/career-assessment", json=body).json() == {"topCareers": []}
    assert "Analytical: 4.5/5" in prompts[0] and "A student named Asha has" in prompts[0] and "EXACT JSON" in prompts[0]
    assert api.post("/api/v1/career-assessment", json={"name": "A", "answers": []}).status_code == 422


def test_both_tools_need_a_login(api, monkeypatch):
    del app.dependency_overrides[student_ai.ai_user]
    called = []
    monkeypatch.setattr(student_ai, "call_matcher", lambda p: called.append(p) or {})
    monkeypatch.setattr(student_ai, "call_assessment", lambda p: called.append(p) or {})
    assert api.post("/api/v1/study-abroad/predict", json=PROFILE).status_code == 401
    assert api.post("/api/v1/career-assessment", json={"name": "A", "answers": [ANSWER]}).status_code == 401
    assert called == []


def test_each_student_has_a_daily_limit(api, db, monkeypatch):
    monkeypatch.setenv("CAREER_ASSESSMENT_DAILY_LIMIT", "2")
    monkeypatch.setattr(student_ai, "call_assessment", lambda p: {"topCareers": []})
    body = {"name": "A", "answers": [ANSWER]}
    assert [api.post("/api/v1/career-assessment", json=body).status_code for _ in range(3)] == [200, 200, 429]
    sign_in("u2")  # another student is not affected
    assert api.post("/api/v1/career-assessment", json=body).status_code == 200
    counts = {k.split("_")[1]: v["count"] for k, v in db.data["studentAiUsage"].items()}
    assert counts == {"u1": 2, "all": 3, "u2": 1}


def test_a_total_daily_cap_stops_many_accounts(api, db, monkeypatch):
    monkeypatch.setenv("STUDENT_AI_DAILY_CAP", "2")
    monkeypatch.setattr(student_ai, "call_matcher", lambda p: {"readinessScore": 1})
    codes = []
    for user_id in ("a", "b", "c"):
        sign_in(user_id)
        codes.append(api.post("/api/v1/study-abroad/predict", json=PROFILE).status_code)
    assert codes == [200, 200, 429]
    own = {k: v["count"] for k, v in db.data["studentAiUsage"].items() if "_c_" in k}
    assert list(own.values()) == [0]  # the refused student's count is handed back


def test_a_failed_ai_call_is_not_counted(api, db, monkeypatch):
    monkeypatch.setenv("STUDY_ABROAD_DAILY_LIMIT", "1")
    def broken(_):
        raise ValueError("down")
    monkeypatch.setattr(student_ai, "call_matcher", broken)
    assert api.post("/api/v1/study-abroad/predict", json=PROFILE).status_code == 502
    monkeypatch.setattr(student_ai, "call_matcher", lambda p: {"readinessScore": 1})
    assert api.post("/api/v1/study-abroad/predict", json=PROFILE).status_code == 200
