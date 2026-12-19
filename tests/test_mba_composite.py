"""IIM shortlisting composite data (data/mba/composite) and its validator (api/mba/composite_models.py)."""
import copy
import json
import re

import pytest

from api.mba.composite_models import (
    COMPOSITE_DIR,
    CURRENT_POLICY_BATCH,
    CompositePolicy,
    load_policies,
    rule_points,
    validate_all,
    validate_policy,
)

POLICIES = load_policies()


def raw(slug: str) -> dict:
    return json.loads((COMPOSITE_DIR / f"{slug}.json").read_text(encoding="utf-8"))


def points(slug: str, component_id: str, value, group=None):
    policy = POLICIES[slug]
    comp = next(c for p in policy.parts for c in p.components if c.id == component_id)
    return rule_points(policy, comp, value, group)


def problems_for(data: dict) -> list[str]:
    return validate_policy(CompositePolicy.model_validate(data))


# ---------------------------------------------------------------- the committed data
def test_committed_data_is_valid():
    assert validate_all() == []


def test_every_iim_has_a_policy_file_and_every_file_cites_quotes():
    iims = {s for s in POLICIES if s.startswith("iim-")}
    assert len(iims) == 21
    for policy in POLICIES.values():
        assert policy.source.kind == "official" and policy.source.quotes
        # Checked in the December 2026 research pass or re-verified since (scripts/mba/reverify_sources.py).
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", policy.source.retrievedAt) and policy.source.retrievedAt >= "2026-12-01"
        for extra in policy.extraSources:
            assert extra.quotes


def test_status_matches_policy_batch():
    for policy in POLICIES.values():
        if policy.status == "published":
            assert policy.policyBatch == CURRENT_POLICY_BATCH and policy.catYear == 2026
        else:
            assert policy.policyBatch < CURRENT_POLICY_BATCH and policy.statusReason


def test_not_published_policies_have_no_formula():
    for slug in ("iim-nagpur", "iim-rohtak"):
        assert POLICIES[slug].status == "not_published"
        assert POLICIES[slug].parts == []


def test_udaipur_2027_29_weights_published_without_computable_rules():
    p = POLICIES["iim-udaipur"]
    assert p.status == "published" and p.policyBatch == "2027-29" and p.catYear == 2026
    assert [part.weight for part in p.parts] == [55, 20]
    assert sum(c.maxPoints for c in p.parts[1].components) == 20
    assert all(not c.computable for part in p.parts for c in part.components)


# ---------------------------------------------------------------- IIM Ahmedabad 2027-29 (Tables 1-2, points 5-9)
@pytest.mark.parametrize(
    "pct,expected",
    [(40, 1), (55, 1), (55.01, 2), (60, 2), (60.5, 3), (70, 3), (75, 5), (80, 5), (80.01, 8), (90, 8), (90.01, 10), (100, 10)],
)
def test_iima_academic_bands(pct, expected):
    assert points("iim-ahmedabad", "class10", pct) == expected
    assert points("iim-ahmedabad", "class12", pct) == expected  # sameAs class10
    assert points("iim-ahmedabad", "graduation", pct) == expected


@pytest.mark.parametrize("months,expected", [(0, 0), (11, 0), (12, 0.2), (24, 2.6), (36, 5.0), (37, 5), (120, 5)])
def test_iima_work_experience(months, expected):
    # Table 2: MF * (months - 11), MF = 0.20, for 12..36 months; 5 above 36.
    assert points("iim-ahmedabad", "workex", months) == pytest.approx(expected)


def test_iima_gender_and_weights():
    assert points("iim-ahmedabad", "gender", "male") == 0
    assert points("iim-ahmedabad", "gender", "female") == 3
    assert points("iim-ahmedabad", "gender", "transgender") == 3
    parts = {p.id: p for p in POLICIES["iim-ahmedabad"].parts}
    assert (parts["cat"].weight, parts["ar"].weight, parts["ar"].maxRaw) == (65, 35, 38)


# ---------------------------------------------------------------- IIM Calcutta 2027-29 (Table 3)
@pytest.mark.parametrize("pct,c10,c12", [(85, 10, 15), (80, 10, 15), (79.99, 8, 12), (70, 6, 9), (65, 4, 6), (60, 2, 3), (59.99, 0, 0)])
def test_iimc_class_bands(pct, c10, c12):
    assert points("iim-calcutta", "class10", pct) == c10
    assert points("iim-calcutta", "class12", pct) == c12


def test_iimc_cat_part_is_not_computable():
    cat = next(p for p in POLICIES["iim-calcutta"].parts if p.id == "cat")
    assert cat.weight == 56 and not cat.components[0].computable


# ---------------------------------------------------------------- IIM Sambalpur 2026-28 (Table 3, interpolated)
@pytest.mark.parametrize(
    "months,expected", [(11, 0), (12, 5), (18, 10), (21, 12.5), (30, 20), (36, 15), (42, 10), (48, 5), (49, 0)]
)
def test_sambalpur_work_experience_interpolates(months, expected):
    assert points("iim-sambalpur", "workex", months) == pytest.approx(expected, abs=1e-6)


def test_sambalpur_cat_score_formula():
    # CAT Score = 0.31*Overall + 0.03*(VARC + QA + DILR): max 40.
    total = sum(points("iim-sambalpur", cid, 100) for cid in ("cat_overall", "cat_varc", "cat_dilr", "cat_qa"))
    assert total == pytest.approx(40)


# ---------------------------------------------------------------- IIM Shillong 2026-28 (Tables 2-3)
@pytest.mark.parametrize("months,expected", [(6, 0), (7, 6), (11, 6), (12, 12), (23, 14), (24, 10), (41, 2), (42, 0)])
def test_shillong_work_experience(months, expected):
    assert points("iim-shillong", "workex", months) == expected


def test_shillong_printed_gaps_score_nothing():
    # The policy prints "75-79.99" and "<74.99": 74.995 falls in neither band, so no points are invented.
    assert points("iim-shillong", "class10", 74.995) is None
    assert points("iim-shillong", "class10", 75) == 2


# ---------------------------------------------------------------- validator negative cases
def test_validator_rejects_missing_quotes():
    data = raw("iim-ahmedabad")
    data["source"]["quotes"] = []
    with pytest.raises(Exception):
        CompositePolicy.model_validate(data)


def test_validator_rejects_missing_source():
    data = raw("iim-ahmedabad")
    del data["source"]
    with pytest.raises(Exception):
        CompositePolicy.model_validate(data)


def test_validator_rejects_computable_unknown_rule():
    data = raw("iim-calcutta")
    data["parts"][0]["components"][0]["computable"] = True
    assert any("unknown rule cannot be computable" in p for p in problems_for(data))


def test_validator_rejects_points_above_max():
    data = raw("iim-ahmedabad")
    data["parts"][1]["components"][0]["rule"]["bands"][-1]["points"] = 11
    assert any("outside 0..10" in p for p in problems_for(data))


def test_validator_rejects_overlapping_bands():
    data = raw("iim-ahmedabad")
    data["parts"][1]["components"][0]["rule"]["bands"][1]["gt"] = 50
    with pytest.raises(Exception):
        CompositePolicy.model_validate(data)


def test_validator_rejects_wrong_part_total():
    data = raw("iim-ahmedabad")
    data["parts"][1]["maxRaw"] = 40
    assert any("maxRaw" in p for p in problems_for(data))


def test_validator_rejects_stale_published_policy():
    data = raw("iim-shillong")
    data["status"] = "published"
    assert any(f"must be for {CURRENT_POLICY_BATCH}" in p for p in problems_for(data))


def test_validator_rejects_not_published_with_parts():
    data = copy.deepcopy(raw("iim-ahmedabad"))
    data["status"] = "not_published"
    data["policyBatch"] = "2026-28"
    data["catYear"] = 2025
    data["statusReason"] = "Test: the policy was not found on the official site."
    assert any("must have no parts" in p for p in problems_for(data))


def test_validator_rejects_incomplete_gender_map():
    data = raw("iim-ahmedabad")
    data["parts"][1]["components"][4]["rule"]["map"] = {"male": 0, "female": 3}
    assert any("gender map" in p for p in problems_for(data))
