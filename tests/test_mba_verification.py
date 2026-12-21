"""CAT College Predictor 2.0 Verification Dashboard: scripts/mba/build_verification.py (status rules, conflicts,
boundary checks, committed output is fresh) and GET /api/v1/mba/admin/verification (api/mba/verification.py)."""

from __future__ import annotations

import copy
import datetime as dt
import json

import pytest

from api.auth import CurrentAdmin, require_admin
from api.main import app
from api.mba import verification
from api.mba.admission_criteria_models import CRITERIA_DIR, DATA_DIR, AdmissionCriteria, RosterEntry, load_all, load_roster
from scripts.mba import build_verification as bv

ROOT = DATA_DIR.parents[1]
COMMITTED = json.loads((DATA_DIR / "verification.json").read_text(encoding="utf-8"))
DATE = COMMITTED["generatedAt"]
TODAY = dt.date.fromisoformat(DATE)
URL = "/api/v1/mba/admin/verification"


def raw(slug: str) -> dict:
    return json.loads((CRITERIA_DIR / f"{slug}.json").read_text(encoding="utf-8"))


def strip_history(data: dict) -> dict:
    out = copy.deepcopy(data)
    for c in out["colleges"]:
        c.pop("history")
    return out


def status_of(doc: dict, tmp_path, segment: str = "government", date: dt.date = TODAY) -> str:
    criteria = AdmissionCriteria.model_validate(doc)
    entry = RosterEntry(slug=criteria.slug, segment=segment, displayOrder=1)
    return bv.build_college(entry, criteria, tmp_path, date, with_history=False)["status"]


# ------------------------------------------------------------------ committed output
def test_committed_verification_json_and_report_are_fresh(tmp_path):
    out = tmp_path / "verification.json"
    assert bv.main(["--date", DATE, "--out", str(out), "--report-dir", str(tmp_path), "--no-history"]) == 0
    fresh = json.loads(out.read_text(encoding="utf-8"))
    assert strip_history(fresh) == strip_history(COMMITTED), "re-run scripts/mba/build_verification.py --date " + DATE
    report = (tmp_path / f"mba-accuracy-{DATE}.md").read_text(encoding="utf-8")
    assert report == (ROOT / "reports" / f"mba-accuracy-{DATE}.md").read_text(encoding="utf-8")


def test_committed_file_covers_the_roster_with_history():
    roster = load_roster()
    assert [c["slug"] for c in COMMITTED["colleges"]] == [e.slug for e in sorted(roster, key=lambda e: e.displayOrder)]
    assert COMMITTED["currentAdmissionBatch"] == "2027-29"
    assert sum(COMMITTED["summary"]["byStatus"].values()) == len(roster)
    for c in COMMITTED["colleges"]:
        assert c["status"] in bv.STATUSES
        assert 1 <= len(c["history"]) <= 5, c["slug"]
        assert {"commit", "date", "subject"} == set(c["history"][0])
        fields = [f["field"] for f in c["fields"]]
        assert fields[0] == "acceptsCat" and {"academicMinimums", "fee", "medianSalary", "deadline"} <= set(fields)


# ------------------------------------------------------------------ status rules
def test_current_batch_all_verified_is_verified(tmp_path):
    assert status_of(raw("vgsom-iit-kharagpur"), tmp_path) == "verified"


def test_older_batch_all_verified_is_partial(tmp_path):
    d = raw("vgsom-iit-kharagpur")
    for c in d["criteria"]:
        c["batch"] = "2026-28"
    assert status_of(d, tmp_path) == "partial"


def test_batch_older_than_admission_minus_two_is_stale(tmp_path):
    d = raw("vgsom-iit-kharagpur")
    for c in d["criteria"]:
        c["batch"] = "2025-27"
    assert status_of(d, tmp_path) == "partial"  # 2025-27 = admission batch - 2: older, not stale
    for c in d["criteria"]:
        c["batch"] = "2024-26"
    assert status_of(d, tmp_path) == "stale"


def test_source_older_than_stale_after_days_is_stale(tmp_path):
    d = raw("vgsom-iit-kharagpur")
    d["acceptsCatSource"]["retrievedAt"] = (TODAY - dt.timedelta(days=400)).isoformat()
    assert status_of(d, tmp_path) == "verified"
    d["acceptsCatSource"]["retrievedAt"] = (TODAY - dt.timedelta(days=401)).isoformat()
    assert status_of(d, tmp_path) == "stale"


def test_one_unverified_criterion_makes_partial(tmp_path):
    d = raw("vgsom-iit-kharagpur")
    d["criteria"][0].update(verified=False, note="Figure not found in the 2027-29 brochure.")
    assert status_of(d, tmp_path) == "partial"


def test_unknown_accepts_cat_is_never_verified(tmp_path):
    d = raw("vgsom-iit-kharagpur")
    d.update(acceptsCat=None, acceptsCatSource=None)
    assert status_of(d, tmp_path) == "partial"


def test_no_criteria_with_sourced_reason_is_verified(tmp_path):
    assert status_of(raw("doms-iit-roorkee"), tmp_path) == "verified"


def test_nothing_verified_is_not_verified(tmp_path):
    d = raw("doms-iit-roorkee")
    d.update(acceptsCat=None, acceptsCatSource=None, academicMinimums=None)
    assert status_of(d, tmp_path) == "not_verified"


def test_criteria_field_rows_group_by_category(tmp_path):
    criteria = AdmissionCriteria.model_validate(raw("iim-ahmedabad"))
    entry = RosterEntry(slug="iim-ahmedabad", segment="iim", displayOrder=1)
    fields = {f["field"]: f for f in bv.college_fields(entry, criteria, DATA_DIR, TODAY)}
    assert {"criteria:General", "criteria:EWS", "criteria:NC-OBC", "criteria:SC", "criteria:ST"} <= set(fields)
    gen = fields["criteria:General"]
    assert gen["verified"] and gen["sourceUrl"].startswith("https://") and gen["retrievedAt"] and not gen["stale"]
    assert fields["fee"]["verified"] and fields["deadline"]["verified"] is False


# ------------------------------------------------------------------ conflicts
def test_real_data_conflicts_include_spjimr_category_mismatch():
    conflicts = bv.find_conflicts(load_roster(), load_all())
    assert any(c["slug"] == "spjimr-mumbai" and c["kind"] == "category_mismatch" and "'All'" in c["detail"]
               and "'General'" in c["detail"] for c in conflicts)
    assert not [c for c in conflicts if c["kind"] == "figure_mismatch"]


def test_figure_mismatch_against_profile_is_reported(tmp_path):
    prof = json.loads((DATA_DIR / "colleges" / "spjimr-mumbai.json").read_text(encoding="utf-8"))
    prof["officialCutoffs"][0]["overall"] = 86
    (tmp_path / "colleges").mkdir()
    (tmp_path / "colleges" / "spjimr-mumbai.json").write_text(json.dumps(prof), encoding="utf-8")
    entry = next(e for e in load_roster() if e.slug == "spjimr-mumbai")
    docs = {"spjimr-mumbai": load_all()["spjimr-mumbai"]}
    kinds = {c["kind"] for c in bv.find_conflicts([entry], docs, tmp_path)}
    assert kinds == {"category_mismatch", "figure_mismatch"}


# ------------------------------------------------------------------ boundary checks
def test_boundary_checks_pass_for_all_real_data():
    result = bv.run_boundary_checks(load_all())
    assert result["criteria"] > 100 and result["checks"] > result["criteria"]
    assert result["failures"] == []


def test_boundary_checks_catch_a_wrong_comparison(monkeypatch):
    def lenient(inst, body):  # treats minimum - 0.01 as a pass
        return [{"status": "meets_minimum", "failedOn": []}]

    monkeypatch.setattr(bv, "evaluate_institute", lenient)
    docs = {"vgsom-iit-kharagpur": load_all()["vgsom-iit-kharagpur"]}
    result = bv.run_boundary_checks(docs)
    assert result["failures"] and all(f["expected"].startswith("below_minimum") for f in result["failures"])


def test_work_experience_minimum_boundary_uses_that_record():
    docs = {"iim-sambalpur": load_all()["iim-sambalpur"]}
    assert any(c.minWorkExMonths for c in docs["iim-sambalpur"].criteria)
    assert bv.run_boundary_checks(docs)["failures"] == []


# ------------------------------------------------------------------ endpoint
def as_role(role: str) -> None:
    app.dependency_overrides[require_admin] = lambda: CurrentAdmin(admin_id=f"{role}@pc.in", email=f"{role}@pc.in",
                                                                   role=role)


def test_endpoint_needs_admin_with_content_or_analytics(api):
    assert api.get(URL).status_code == 401
    for role in ("marketing", "mbaSupport", "mbaTestManager"):
        as_role(role)
        assert api.get(URL).status_code == 403, role
    for role in ("mbaFaculty", "mbaAnalyst", "superAdmin", "COURSE"):
        as_role(role)
        res = api.get(URL)
        assert res.status_code == 200, role
    assert res.headers["cache-control"] == "private, no-store"
    assert res.json() == COMMITTED


@pytest.mark.parametrize("content", [None, "{not json", "[]"])
def test_endpoint_is_404_safe(api, tmp_path, monkeypatch, content):
    path = tmp_path / "verification.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(verification, "VERIFICATION_PATH", path)
    as_role("mbaAnalyst")
    res = api.get(URL)
    assert res.status_code == 200
    body = res.json()
    assert body["colleges"] == [] and body["message"] and body["summary"] is None
