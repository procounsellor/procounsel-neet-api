"""POST /eligibility: minimums that depend on work experience (IIM Sambalpur's General minimum)."""
import json
from pathlib import Path

import pytest

from api.mba.program_models import EligibilityInput, InstituteRecord
from api.mba.programs import evaluate_institute

DATA = Path(__file__).resolve().parents[1] / "data" / "mba" / "programs"


def load(slug: str) -> InstituteRecord:
    return InstituteRecord.model_validate(json.loads((DATA / f"{slug}.json").read_text(encoding="utf-8")))


SAMBALPUR = load("iim-sambalpur")


def check(**kw):
    body = EligibilityInput(category="General", **kw)
    [result] = evaluate_institute(SAMBALPUR, body)
    return result


def test_every_programmes_file_still_validates():
    for path in DATA.glob("*.json"):
        InstituteRecord.model_validate(json.loads(path.read_text(encoding="utf-8")))


@pytest.mark.parametrize(
    "months,overall,status,minimum",
    [
        (12, 86, "meets_minimum", 85),   # one year of relevant experience: 85
        (36, 85, "meets_minimum", 85),
        (11, 86, "below_minimum", 90),   # under a year: 90
        (0, 89.99, "below_minimum", 90),
        (0, 90, "meets_minimum", 90),
        (24, 84.9, "below_minimum", 85),
    ],
)
def test_sambalpur_general_male_minimum_follows_work_experience(months, overall, status, minimum):
    r = check(gender="Male", overall=overall, workExMonths=months)
    assert r["status"] == status
    assert r["thresholds"]["overall"] == minimum


def test_without_work_experience_only_the_undecidable_band_is_unknown():
    assert check(gender="Male", overall=95)["status"] == "meets_minimum"  # clears 90 either way
    assert check(gender="Male", overall=80)["status"] == "below_minimum"  # under 85 either way
    r = check(gender="Male", overall=87)
    assert r["status"] == "unknown" and "work experience" in r["notes"]


def test_women_need_85_whatever_their_experience():
    assert check(gender="Female", overall=85)["status"] == "meets_minimum"
    assert check(gender="Female", overall=85, workExMonths=0)["thresholds"]["overall"] == 85


def test_transgender_candidates_are_not_covered_by_the_policy():
    r = check(gender="Transgender", overall=99, workExMonths=24)
    assert r["status"] == "unknown" and "no minimum" in r["notes"]


def test_institutes_without_conditional_minimums_ignore_work_experience():
    iima = load("iim-ahmedabad")
    a = evaluate_institute(iima, EligibilityInput(category="General", overall=96, varc=90, dilr=90, qa=90))
    b = evaluate_institute(iima, EligibilityInput(category="General", overall=96, varc=90, dilr=90, qa=90, workExMonths=40))
    assert a == b and a[0]["status"] == "meets_minimum"


def test_a_conditional_record_needs_an_unconditional_sibling():
    data = json.loads((DATA / "iim-sambalpur.json").read_text(encoding="utf-8"))
    data["cutoffs"] = [c for c in data["cutoffs"] if not (c["gender"] == "Male" and "minWorkExMonths" not in c)]
    with pytest.raises(ValueError, match="no record for candidates without that experience"):
        InstituteRecord.model_validate(data)


def _only_conditional_for_men() -> InstituteRecord:
    """Sambalpur with the men's unconditional record removed (the model refuses that on load, so built in memory)."""
    cutoffs = [c for c in SAMBALPUR.cutoffs if not (c.gender == "Male" and c.minWorkExMonths is None)]
    assert any(c.gender == "Male" and c.minWorkExMonths for c in cutoffs)
    return SAMBALPUR.model_copy(update={"cutoffs": cutoffs})


@pytest.mark.parametrize("months", [0, 11])
def test_only_a_conditional_record_and_too_little_experience_is_unknown(months):
    body = EligibilityInput(category="General", gender="Male", overall=99, workExMonths=months)
    [r] = evaluate_institute(_only_conditional_for_men(), body)
    assert r["status"] == "unknown" and r["thresholds"] is None
    assert "only for candidates with at least 12 months of relevant work experience" in r["notes"]


@pytest.mark.parametrize("months,overall,status", [(12, 86, "meets_minimum"), (40, 84, "below_minimum")])
def test_only_a_conditional_record_applies_when_the_student_qualifies(months, overall, status):
    body = EligibilityInput(category="General", gender="Male", overall=overall, workExMonths=months)
    [r] = evaluate_institute(_only_conditional_for_men(), body)
    assert r["status"] == status and r["thresholds"]["overall"] == 85


def test_only_a_conditional_record_without_experience_given_is_unknown():
    [r] = evaluate_institute(_only_conditional_for_men(), EligibilityInput(category="General", gender="Male", overall=99))
    assert r["status"] == "unknown" and "give your work experience" in r["notes"]
