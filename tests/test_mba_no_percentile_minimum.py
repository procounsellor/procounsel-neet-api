"""IIM Bangalore 2027-29: no CAT 2026 percentile minimum (``noPercentileMinimum`` cutoff records).

The 2027-29 procedure sets only "a minimum raw score that is positive in all sections of CAT-2026"; its Annexure I
percentiles are the 2026-28 batch's. POST /eligibility must not hold CAT 2026 takers to those 2026-28 figures.
"""
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from api.mba.program_models import CutoffRecord, EligibilityInput, InstituteRecord
from api.mba.programs import PROGRAMS, evaluate_institute, invalidate_programs
from scripts.mba import import_programs

DATA = Path(__file__).resolve().parents[1] / "data" / "mba" / "programs"
CATEGORIES = ("General", "EWS", "NC-OBC", "SC", "ST")


def raw(slug: str) -> dict:
    return json.loads((DATA / f"{slug}.json").read_text(encoding="utf-8"))


def load(slug: str) -> InstituteRecord:
    return InstituteRecord.model_validate(raw(slug))


IIMB = load("iim-bangalore")
SOURCE = {"kind": "official", "title": "Policy", "url": "https://example.org/p.pdf", "retrievedAt": "2026-12-20"}


def record(**kw) -> dict:
    return {"policyBatch": "2027-29", "category": "General", "source": SOURCE, **kw}


# ------------------------------------------------------------------ model
def test_null_thresholds_rejected_without_the_flag():
    with pytest.raises(ValidationError, match="without any threshold"):
        CutoffRecord.model_validate(record(notes="x"))


def test_flag_with_a_threshold_rejected():
    for attr in ("overall", "varc", "dilr", "qa"):
        with pytest.raises(ValidationError, match="must not hold thresholds"):
            CutoffRecord.model_validate(record(noPercentileMinimum=True, notes="x", **{attr: 50}))


def test_flag_needs_notes():
    for notes in (None, "  "):
        with pytest.raises(ValidationError, match="needs notes"):
            CutoffRecord.model_validate(record(noPercentileMinimum=True, notes=notes))


def test_flag_with_null_thresholds_and_notes_is_valid():
    r = CutoffRecord.model_validate(record(noPercentileMinimum=True, notes="Positive raw score in every section."))
    assert r.noPercentileMinimum and r.overall is None
    assert CutoffRecord.model_validate(record(overall=90)).noPercentileMinimum is False


# ------------------------------------------------------------------ data file
def test_iimb_holds_2027_29_no_minimum_rows_mirroring_2026_28():
    rows = raw("iim-bangalore")["cutoffs"]
    new = [r for r in rows if r["policyBatch"] == "2027-29"]
    old = [r for r in rows if r["policyBatch"] == "2026-28"]
    key = lambda r: (r["category"], r["pwd"], r.get("gender"), r.get("minWorkExMonths"))  # noqa: E731
    assert sorted(map(key, new)) == sorted(map(key, old)) and len(new) == 10
    assert {r["category"] for r in new} == set(CATEGORIES)
    for r in new:
        assert r["noPercentileMinimum"] is True
        assert (r["overall"], r["varc"], r["dilr"], r["qa"]) == (None, None, None, None)
        assert "positive raw score in every section (not checked here)" in r["notes"]
        assert r["source"]["url"].endswith("PGP-admissions-process-2027.pdf")
        assert "positive in all sections of CAT-2026" in r["source"]["quote"]
    assert all(r["overall"] for r in old)  # last year's table is kept as history
    assert not any(r.get("noPercentileMinimum") for r in old)


def test_import_programs_load_accepts_the_files():
    docs, errors = import_programs.load(sorted(DATA.glob("*.json")))
    assert errors == []
    iimb = next(d for d in docs if d["slug"] == "iim-bangalore")
    assert sum(1 for c in iimb["cutoffs"] if c["noPercentileMinimum"]) == 10


# ------------------------------------------------------------------ eligibility
@pytest.mark.parametrize("category", CATEGORIES)
@pytest.mark.parametrize("pwd", [False, True])
def test_iimb_meets_minimum_with_note_for_every_group(category, pwd):
    [r] = evaluate_institute(IIMB, EligibilityInput(category=category, pwd=pwd, overall=60.00))
    assert r["status"] == "meets_minimum"
    assert r["policyBatch"] == "2027-29"
    assert r["failedOn"] == [] and r["notChecked"] == []
    assert r["thresholds"] == {"overall": None, "varc": None, "dilr": None, "qa": None}
    assert "no CAT 2026 percentile minimum" in r["notes"] and "not checked here" in r["notes"]
    assert r["source"]["url"].endswith("PGP-admissions-process-2027.pdf")


def test_iimb_2026_28_figures_no_longer_applied():
    # 60.00 overall and low sectionals were below_minimum against the 2026-28 General 85 (80/75/75).
    [r] = evaluate_institute(IIMB, EligibilityInput(category="General", overall=60.00, varc=10, dilr=10, qa=10))
    assert r["status"] == "meets_minimum" and r["thresholds"]["overall"] is None
    [r] = evaluate_institute(IIMB, EligibilityInput(category="General", gender="Female", workExMonths=0, overall=0))
    assert r["status"] == "meets_minimum"


def test_other_iims_still_use_their_figures():
    sambalpur = load("iim-sambalpur")
    [r] = evaluate_institute(sambalpur, EligibilityInput(category="General", gender="Male", workExMonths=0, overall=89.99))
    assert r["status"] == "below_minimum" and r["thresholds"]["overall"] == 90 and r["policyBatch"] == "2026-28"
    for slug in ("iim-ahmedabad", "iim-indore", "iim-visakhapatnam"):
        results = evaluate_institute(load(slug), EligibilityInput(category="General", overall=60.00))
        assert results and all(x["status"] == "below_minimum" for x in results), slug
    for path in DATA.glob("*.json"):
        if path.stem != "iim-bangalore":
            assert not any(c.get("noPercentileMinimum") for c in json.loads(path.read_text(encoding="utf-8"))["cutoffs"])


def test_post_eligibility_and_program_detail(api, db):
    for slug in ("iim-bangalore", "iim-sambalpur"):
        doc = raw(slug)
        db.collection(PROGRAMS).document(slug).set({k: v for k, v in doc.items() if k != "slug"})
    invalidate_programs()
    try:
        res = api.post("/api/v1/mba/eligibility", json={"category": "General", "overall": 60.0})
        assert res.status_code == 200
        by_slug = {r["slug"]: r for r in res.json()["results"]}
        b = by_slug["iim-bangalore"]
        assert b["status"] == "meets_minimum" and b["policyBatch"] == "2027-29"
        assert b["thresholds"] == {"overall": None, "varc": None, "dilr": None, "qa": None}
        assert "positive raw score in every section" in b["notes"]
        assert by_slug["iim-sambalpur"]["status"] in ("below_minimum", "unknown")
        detail = api.get("/api/v1/mba/programs/iim-bangalore").json()
        flags = {(c["policyBatch"], c["noPercentileMinimum"]) for c in detail["cutoffs"]}
        assert flags == {("2027-29", True), ("2026-28", False)}
        assert "quote" not in detail["cutoffs"][0]["source"]
    finally:
        invalidate_programs()
