"""CAT College Predictor 2.0 data: data/mba/admission-criteria/*.json, data/mba/predictor-roster.json and the
validator in api/mba/admission_criteria_models.py."""
import copy
import json

import pytest
from pydantic import ValidationError

from api.mba.admission_criteria_models import (
    CRITERIA_DIR,
    DATA_DIR,
    AdmissionCriteria,
    load_all,
    load_criteria,
    load_roster,
)

ROSTER = load_roster()
DOCS = load_all()
PERCENTILE_KINDS = ("min_percentile", "past_closing_percentile")
# Roster slug -> cat-cutoffs/<slug>.json where the file name differs.
CAT_CUTOFF_FILE = {"spjimr-mumbai": "spjimr"}


def raw(slug: str) -> dict:
    return json.loads((CRITERIA_DIR / f"{slug}.json").read_text(encoding="utf-8"))


def test_every_file_validates_and_slug_matches_file_name():
    for path in sorted(CRITERIA_DIR.glob("*.json")):
        doc = load_criteria(path)
        assert doc.slug == path.stem


def test_roster_and_files_are_one_to_one():
    roster_slugs = [e.slug for e in ROSTER]
    assert sorted(roster_slugs) == sorted(DOCS)
    for e in ROSTER:
        assert DOCS[e.slug].segment == e.segment, e.slug
        if e.profileSlug is not None:
            assert (DATA_DIR / "colleges" / f"{e.profileSlug}.json").exists(), e.slug
        assert (e.dubaiSlug is not None) == (e.segment == "international"), e.slug


def test_roster_profile_slug_set_whenever_a_profile_exists():
    for e in ROSTER:
        exists = (DATA_DIR / "colleges" / f"{e.slug}.json").exists()
        assert (e.profileSlug == e.slug) if exists else e.profileSlug is None, e.slug


def test_roster_covers_all_iims():
    iims = {p.stem for p in (DATA_DIR / "programs").glob("*.json")}
    assert {e.slug for e in ROSTER if e.segment == "iim"} == iims


def test_spjimr_and_sp_jain_dubai_are_distinct():
    spjimr, spj = DOCS["spjimr-mumbai"], DOCS["sp-jain-dubai"]
    assert spjimr.segment == "private" and spj.segment == "international"
    assert spjimr.name != spj.name
    assert spjimr.acceptsCatSource.url != spj.acceptsCatSource.url
    assert "spjimr" in spjimr.acceptsCatSource.url and "spjain.ae" in spj.acceptsCatSource.url
    entry = next(e for e in ROSTER if e.slug == "sp-jain-dubai")
    assert entry.dubaiSlug == "sp-jain-dubai" and entry.profileSlug is None


def test_verified_criteria_have_quote_and_https_source():
    for slug, doc in DOCS.items():
        for c in doc.criteria:
            assert c.source.url.startswith("https://"), slug
            if c.verified:
                assert c.quote and c.quote.strip(), slug
            else:
                assert c.note and c.note.strip(), slug


def test_no_percentile_above_100():
    for slug, doc in DOCS.items():
        for c in doc.criteria:
            for v in (c.overall, c.varc, c.dilr, c.qa):
                assert v is None or 0 <= v <= 100, slug


def test_iim_criteria_equal_programs_figures():
    for e in ROSTER:
        if e.segment != "iim":
            continue
        doc = DOCS[e.slug]
        prog = json.loads((DATA_DIR / "programs" / f"{e.slug}.json").read_text(encoding="utf-8"))
        rows = [c for c in prog["cutoffs"] if c.get("programCode") is None]
        latest = max(c["policyBatch"] for c in rows)
        if e.slug == "iim-bangalore":
            # No CAT 2026 percentile minimum: criteria say "none", programs/ says noPercentileMinimum for 2027-29.
            assert [c.kind for c in doc.criteria] == ["none"]
            assert latest == doc.criteria[0].batch == "2027-29"
            assert all(c.get("noPercentileMinimum") for c in rows if c["policyBatch"] == latest)
            continue
        assert not any(c.get("noPercentileMinimum") for c in rows), e.slug
        expected = {
            (c["policyBatch"], c["category"], c["pwd"], c.get("gender"), c.get("minWorkExMonths")):
                (c.get("overall"), c.get("varc"), c.get("dilr"), c.get("qa"))
            for c in rows if c["policyBatch"] == latest
        }
        got = {
            (c.batch, c.category, c.pwd, c.gender, c.minWorkExMonths): (c.overall, c.varc, c.dilr, c.qa)
            for c in doc.criteria
        }
        assert got == expected, e.slug
        assert all(c.kind == "min_percentile" and c.verified for c in doc.criteria), e.slug
        if latest != "2027-29":
            assert any("2027-29" in n for n in doc.notes), e.slug


def test_iim_bangalore_has_no_cat_2026_percentile_minimum():
    doc = DOCS["iim-bangalore"]
    (c,) = doc.criteria
    assert c.kind == "none" and c.gate == "minimum_eligibility" and c.batch == "2027-29"
    assert "positive in all sections" in c.quote
    assert any("2026-28" in n for n in doc.notes)


def test_cat_cutoffs_figures_match():
    checked = 0
    for e in ROSTER:
        path = DATA_DIR / "cat-cutoffs" / f"{CAT_CUTOFF_FILE.get(e.slug, e.slug)}.json"
        if not path.exists():
            continue
        rows = json.loads(path.read_text(encoding="utf-8"))["cutoffs"]
        for c in DOCS[e.slug].criteria:
            if c.kind not in PERCENTILE_KINDS:
                continue
            for r in rows:
                cat, pwd = ("All", True) if r["category"] == "PwD" else (r["category"], None)
                if r["batch"] != c.batch or cat != c.category or (pwd is True) != (c.pwd is True):
                    continue
                # The first matching row is the flagship programme (e.g. FORE PGDM before PGDM(IB)).
                assert (c.overall, c.varc, c.dilr, c.qa) == (r["overall"], r["varc"], r["dilr"], r["qa"]), e.slug
                checked += 1
                break
    assert checked >= 10


def test_composite_cutoffs_match_college_profiles():
    for e in ROSTER:
        doc = DOCS[e.slug]
        comps = [c for c in doc.criteria if c.kind == "composite_cutoff"]
        if not comps or e.profileSlug is None:
            continue
        prof = json.loads((DATA_DIR / "colleges" / f"{e.profileSlug}.json").read_text(encoding="utf-8"))
        values = {(r["batch"], float(r["overall"])) for r in prof["officialCutoffs"]}
        for c in comps:
            assert (c.batch, float(c.value)) in values, (e.slug, c.category, c.value)


def test_spjimr_minimum_is_eligibility_not_shortlist():
    (c,) = DOCS["spjimr-mumbai"].criteria
    assert (c.kind, c.gate, c.category, c.overall, c.varc, c.dilr, c.qa) == (
        "min_percentile", "minimum_eligibility", "All", 85, 75, 75, 75)
    prof = json.loads((DATA_DIR / "colleges" / "spjimr-mumbai.json").read_text(encoding="utf-8"))
    assert {r["stage"] for r in prof["officialCutoffs"]} == {"minimum_to_apply"}


def test_colleges_without_criteria_explain_why():
    for slug, doc in DOCS.items():
        if not doc.criteria:
            assert doc.noCutoffReason, slug
    assert "There is no fixed cut-off" in DOCS["imi-delhi"].noCutoffReason


# ------------------------------------------------------------------ validator rules
def _bad(mutate):
    d = copy.deepcopy(raw("vgsom-iit-kharagpur"))
    mutate(d)
    with pytest.raises(ValidationError):
        AdmissionCriteria.model_validate(d)


def test_validator_rejects_percentile_above_100():
    _bad(lambda d: d["criteria"][0].update(overall=101))


def test_validator_rejects_composite_with_percentile():
    _bad(lambda d: d["criteria"][0].update(kind="composite_cutoff", metric="x", scale=100, value=50))


def test_validator_rejects_composite_without_scale():
    d = copy.deepcopy(raw("dms-iit-delhi"))
    d["criteria"][0]["scale"] = None
    with pytest.raises(ValidationError):
        AdmissionCriteria.model_validate(d)


def test_validator_rejects_verified_without_quote():
    _bad(lambda d: d["criteria"][0].update(quote=None))


def test_validator_rejects_http_source():
    _bad(lambda d: d["criteria"][0]["source"].update(url="http://som.iitkgp.ac.in/MBA/selectionprocess.php"))


def test_validator_rejects_bad_batch():
    _bad(lambda d: d["criteria"][0].update(batch="2027-28"))


def test_validator_rejects_unknown_field():
    _bad(lambda d: d.update(cutoff=90))


def test_slug_must_equal_file_name(tmp_path):
    d = raw("vgsom-iit-kharagpur")
    p = tmp_path / "other-slug.json"
    p.write_text(json.dumps(d), encoding="utf-8")
    with pytest.raises(ValueError):
        load_criteria(p)
