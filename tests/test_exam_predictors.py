"""Every exam cut-off file is well formed, and the shared predictor compares it correctly."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from api import exam_predictors as ep
from api.main import app

client = TestClient(app)
URL = "/api/v1/exam-predictors"


@pytest.mark.parametrize("exam", ep.EXAMS)
def test_data_file(exam):
    data = ep.load_exam(exam)
    assert data["exam"] == exam and data["metric"] in ep.BANDS and data["year"] and data["rows"] and data["sources"]
    assert all(s["title"] and s["publisher"] and s["url"].startswith("http") for s in data["sources"])
    for row in data["rows"]:
        assert row["college"].strip() and row["course"].strip() and row["category"].strip(), row
        assert row["kind"] in ("closing", "minimum") and 0 <= row["source"] < len(data["sources"]), row
        assert isinstance(row["cutoff"], (int, float)) and (row["cutoff"] >= 0 or data["metric"] == "score"), row  # CUET PG has negative marking
        if data["metric"] == "rank":
            assert row["cutoff"] >= 1, row
        if data["metric"] == "percentile":
            assert row["cutoff"] <= 100, row
        if data["metric"] == "score":
            assert row["cutoff"] <= row["maxScore"], row


@pytest.mark.parametrize("exam", ep.EXAMS)
def test_every_category_predicts_its_own_cutoffs(exam):
    """A student exactly on a published cut-off is shown that college, for a sample row of every category."""
    data = ep.load_exam(exam)
    sample = {(r["category"], r.get("gender")): r for r in data["rows"] if r["cutoff"] > 0}
    for (category, gender), row in sample.items():
        seat = (gender or "").lower()
        body = {"value": row["cutoff"], "category": category, "quota": row.get("quota"), "limit": 300,
                "course": row["course"],
                "gender": "Female" if seat.startswith("female") else "Male" if seat.startswith("male") else None}
        if row.get("university"):
            body |= {"university": row["university"], "limit": 500}
            body["quota"] = data.get("ownStudentQuotas", {}).get(row.get("quota"), {}).get("only")
        if data["metric"] == "score":
            body["max_score"] = row["maxScore"]
        reply = client.post(f"{URL}/{exam}/predict", json=body)
        assert reply.status_code == 200, reply.text
        assert row["college"] in {c["college"] for c in reply.json()["colleges"]}, row


@pytest.mark.parametrize("exam", ep.EXAMS)
def test_options(exam):
    body = client.get(f"{URL}/{exam}/options").json()
    assert body["categories"][""] and body["colleges"] and body["sources"]


FAKE = {
    "exam": "x", "metric": "rank", "year": "2026", "round": "R1", "quotaRule": "domicile",
    "sources": [{"title": "t", "publisher": "p", "url": "https://e.x"}], "notes": [],
    "rows": [{"college": n, "course": "C", "category": "General", "cutoff": c, "kind": "closing", "source": 0,
              "quota": q, "gender": g}
             for n, c, q, g in [("Top", 500, None, None), ("Close", 1000, None, None), ("Near", 950, None, None),
                                ("Safe", 5000, None, None), ("Kerala", 9000, "Kerala", None),
                                ("Women", 9000, None, "Female-only")]],
}


@pytest.fixture
def fake(monkeypatch):
    def use(**changes):
        monkeypatch.setattr(ep, "exam_or_404", lambda _exam: {**FAKE, **changes})
    use()
    return use


def predict(**body):
    reply = client.post(f"{URL}/x/predict", json={"category": "General", **body})
    assert reply.status_code == 200, reply.text
    return {c["college"]: c["chance"] for c in reply.json()["colleges"]}


def test_rank_bands_and_order(fake):
    assert list(predict(value=1000).items()) == [("Safe", "High"), ("Close", "Medium"), ("Near", "Low")]


def test_domicile_and_women_seats_need_the_matching_student(fake):
    assert "Kerala" in predict(value=1000, quota="Kerala") and "Kerala" not in predict(value=1000, quota="Goa")
    assert "Safe" in predict(value=1000, quota="Kerala")  # all-India seats stay
    assert "Women" in predict(value=1000, gender="Female") and "Women" not in predict(value=1000, gender="Male")


@pytest.mark.parametrize("metric, value, cutoff, expected", [
    ("percentile", 99.5, 99.0, "High"), ("percentile", 99.0, 99.0, "Medium"),
    ("percentile", 98.9, 99.0, "Low"), ("percentile", 98.0, 99.0, None), ("percentile", 100, 100, "Medium"),
    ("score", 700, 600, "High"), ("score", 600, 600, "Medium"), ("score", 590, 600, "Low"), ("score", 500, 600, None),
])
def test_other_metrics(metric, value, cutoff, expected):
    assert ep.chance(metric, "closing", value, cutoff) == expected


def test_published_minimum_is_met_or_not_never_a_chance():
    assert ep.chance("percentile", "minimum", 95, 95) == "Eligible"
    assert ep.chance("percentile", "minimum", 94.9, 95) is None


def test_bad_input(fake):
    post = lambda **b: client.post(f"{URL}/x/predict", json={"category": "General", **b}).status_code
    assert post(value=10.5) == 400 and post(value=0) == 422 and post(value=-1) == 422
    fake(metric="percentile")
    assert post(value=101) == 400
    fake(metric="score", rows=[{**FAKE["rows"][0], "maxScore": m} for m in (300, 1000)])
    assert post(value=200) == 400 and post(value=400, max_score=300) == 400 and post(value=5, max_score=7) == 400


def test_unknown_exam():
    assert client.get(f"{URL}/nope/options").status_code == 404
    assert client.post(f"{URL}/../x/predict", json={"value": 1, "category": "a"}).status_code == 404


def test_one_figure_for_everyone_covers_every_category():
    def cutoff(category, course):
        reply = client.post("/api/v1/exam-predictors/xat/predict", json={"value": 99, "category": category, "limit": 500})
        return {(c["college"].split(" (")[0], x["course"]): x["cutoff"] for c in reply.json()["colleges"] for x in c["courses"]}.get(course)
    xiss, imt = ("Xavier Institute of Social Service", "PGDM - HRM"), ("Institute of Management Technology", "PGDM")
    assert [cutoff(c, xiss) for c in ("General", "SC", "EWS")] == [60, 45, 60]
    assert cutoff("SC", imt) == cutoff("General", imt) == 70
    assert cutoff("SC", ("National Insurance Academy", "PGDM")) == 75
    assert "Reserved category" not in client.get("/api/v1/exam-predictors/xat/options").json()["categories"][""]


def test_cuet_keeps_universities_and_own_student_lists_apart():
    def ask(**extra):
        body = {"value": 250, "category": "General", "gender": "Female", "limit": 500, **extra}
        return client.post("/api/v1/exam-predictors/cuet-pg/predict", json=body).json()["colleges"]
    quotas = lambda rows: {x["quota"] for c in rows for x in c["courses"]}
    assert quotas(ask(university="Delhi University")) == {"Open to all candidates"}
    assert "Delhi University students only" in quotas(ask(university="Delhi University", quota="Delhi University"))
    assert quotas(ask(university="Banaras Hindu University", quota="Banaras Hindu University")) == {"BHU students"}
    assert "BHU students" not in quotas(ask(university="Banaras Hindu University"))
    bad = client.post("/api/v1/exam-predictors/cuet-ug/predict",
                      json={"value": 400, "max_score": 1000, "category": "General", "university": "Banaras Hindu University"})
    assert bad.status_code == 400


def test_womens_colleges_need_a_woman():
    def names(gender):
        body = {"value": 990, "max_score": 1000, "category": "General", "university": "Delhi University", "gender": gender, "limit": 500}
        return {c["college"] for c in client.post("/api/v1/exam-predictors/cuet-ug/predict", json=body).json()["colleges"]}
    assert "Miranda House" in names("Female") and "Miranda House" not in names("Male") and "Hindu College" in names("Male")
