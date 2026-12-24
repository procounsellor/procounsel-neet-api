from __future__ import annotations

import pytest

from api import student_ai

PROFILE = {"studyLevel": "Masters", "fieldOfStudy": "Data science", "currentQualification": "B.Tech", "score": "8.1",
           "scoreScale": "CGPA out of 10", "backlogs": 0, "englishTest": "IELTS", "englishScore": "7",
           "annualBudget": "INR 25-40 lakh per year", "intake": "September 2027",
           "preferredCountries": ["Ireland", "Ireland", "Germany"], "workExperienceYears": 1.5}
ANSWER = {"question": "I like puzzles", "category": "Analytical", "answer": "Agree", "score": 4}


@pytest.fixture(autouse=True)
def _ready(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    student_ai.MATCHER_BUCKET.reset()
    student_ai.ASSESS_BUCKET.reset()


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
