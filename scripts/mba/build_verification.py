"""CAT College Predictor 2.0: build the Verification Dashboard data and the accuracy report.

    python -m scripts.mba.build_verification [--date 2026-12-21] [--out data/mba/verification.json]
                                             [--report-dir reports] [--no-history]

Reads (never writes) the predictor data:
- data/mba/predictor-roster.json and data/mba/admission-criteria/<slug>.json (api/mba/admission_criteria_models.py);
- the linked profile: data/mba/colleges/<profileSlug>.json, or data/mba/programs/<slug>.json for an IIM;
- data/mba/cat-cutoffs/<file>.json, only to cross-check figures.

Writes data/mba/verification.json (served to the Admin panel by GET /api/v1/mba/admin/verification, see
docs/mba-api.md) and reports/mba-accuracy-<date>.md. ``--date`` (default today) is the only clock used, so
the same data and date always give the same files (apart from ``history``, read from git).

Fields (one row per checked item of a college; ``stale``/``verified`` per row)
------------------------------------------------------------------------------
- ``acceptsCat``: verified when acceptsCat is true or false (the validator then requires acceptsCatSource);
  null (unknown) is not verified.
- ``criteria:<Category>``: one row per category in the criteria file, covering every row of that category
  (PwD, gender and work-experience variants). Verified when every one of those rows is verified (read in the
  official source quoted in ``quote``); ``retrievedAt`` is the oldest of their sources; the row is stale when
  its batch is older than the admission batch minus two (see below) or its source is too old.
- ``academicMinimums``: verified when a verbatim quote of the academic rule is held.
- ``fee`` / ``medianSalary``: an IIM's flagship programme in programs/<slug>.json (verified = official source
  with a verbatim quote); any other college's first programme in its profile (verified = the figure is present
  and its source URL is listed in the profile's ``sources`` with a retrieval date); no profile = not verified.
- ``deadline``: the profile's keyDates.applicationDeadline with keyDates.source (as for fee); IIMs: not held.

A row's source is stale when its ``retrievedAt`` is more than the college's ``staleAfterDays`` (400) days
before ``--date``.

College status (the first rule that applies)
--------------------------------------------
1. ``stale``: ``criteriaBatch`` (latest batch among the criteria) is older than the admission batch minus two
   (for 2027-29: older than 2025-27), or any row's source is stale.
2. ``verified``: acceptsCat is known, every criterion is verified, and either ``criteriaBatch`` equals the
   admission batch, or the college has no criteria and its ``noCutoffReason`` has a source (acceptsCatSource:
   the admission document in which the absence of a cut-off was read).
3. ``partial``: at least one row is verified.
4. ``not_verified``: nothing is verified.

``summary.staleCount`` and ``summary.notVerifiedCount`` count rows (items), not colleges; college counts are in
``summary.byStatus``.

Cross-file conflicts (report and ``conflicts`` in the JSON)
-----------------------------------------------------------
- IIMs: criteria vs the latest-batch minimums in programs/<slug>.json (what POST /eligibility uses; a latest batch
  of ``noPercentileMinimum`` records agrees with criteria that hold no percentile minimum for that batch);
- criteria vs cat-cutoffs/<file>.json rows of the same batch (first matching row = flagship programme);
- criteria vs the profile's ``officialCutoffs`` (CAT rows of the criteria's batches), with category names
  normalised ("GN/EWS", "OBC", "PWD", "(additional women category)"); "All" against "General" is a category
  mismatch even when the figures agree;
- acceptsCat vs the profile programme's ``examsAccepted``.

Boundary checks
---------------
For every ``min_percentile`` criterion a one-record institute is evaluated with
``api.mba.programs.evaluate_institute`` (the POST /eligibility code): percentiles exactly equal to every minimum
must give ``meets_minimum``, and each minimum minus 0.01 (others at their minimum) must give ``below_minimum``
failing on that section only. ``run_boundary_checks()`` is also called from the tests.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # allow `python scripts/mba/build_verification.py`
    sys.path.insert(0, str(ROOT))

from api.mba.admission_criteria_models import (  # noqa: E402
    ADMISSION_BATCH,
    AdmissionCriteria,
    RosterEntry,
    load_all,
    load_roster,
)
from api.mba.program_models import EligibilityInput, InstituteRecord  # noqa: E402
from api.mba.programs import evaluate_institute  # noqa: E402

DATA_DIR = ROOT / "data" / "mba"
OUT_PATH = DATA_DIR / "verification.json"
REPORT_DIR = ROOT / "reports"
CAT_CUTOFF_FILE = {"spjimr-mumbai": "spjimr"}  # roster slug -> cat-cutoffs file name where they differ
STATUSES = ("verified", "partial", "not_verified", "stale")
SEGMENTS = ("iim", "government", "private", "international")
PERCENTILE_KINDS = ("min_percentile", "past_closing_percentile")
SECTIONS = (("overall", "overall"), ("varc", "VARC"), ("dilr", "DILR"), ("qa", "QA"))
STEP = 0.01


# ---------------------------------------------------------------- helpers
def _batch_start(batch: str) -> int:
    return int(batch[:4])


def batch_is_stale(batch: str | None, admission_batch: str = ADMISSION_BATCH) -> bool:
    return batch is not None and _batch_start(batch) < _batch_start(admission_batch) - 2


def source_is_stale(retrieved_at: str | None, today: dt.date, stale_after_days: int) -> bool:
    if not retrieved_at:
        return False
    return (today - dt.date.fromisoformat(retrieved_at)).days > stale_after_days


def _num(v: Any) -> str:
    if v is None:
        return "-"
    f = float(v)
    return str(int(f)) if f.is_integer() else f"{f:g}"


def _read(path: Path) -> dict[str, Any] | None:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _row(field: str, value: Any, verified: bool, url: str | None, retrieved: str | None, stale: bool,
         note: str | None = None) -> dict[str, Any]:
    return {"field": field, "value": value, "verified": verified, "sourceUrl": url, "retrievedAt": retrieved,
            "stale": stale, "note": note}


def _criterion_figure(c: Any) -> str:
    if c.kind == "composite_cutoff":
        return f"{c.metric} {_num(c.value)}/{_num(c.scale)}"
    if c.kind == "none":
        return "no percentile figure"
    return " ".join(f"{label} {_num(getattr(c, attr))}" for attr, label in SECTIONS if getattr(c, attr) is not None)


def _criterion_label(c: Any) -> str:
    bits = [c.category]
    if c.pwd:
        bits.append("PwD")
    if c.gender:
        bits.append(c.gender)
    if c.minWorkExMonths:
        bits.append(f"{c.minWorkExMonths}+ months work-ex")
    return " ".join(bits)


# ---------------------------------------------------------------- fields
def _criteria_rows(doc: AdmissionCriteria, today: dt.date) -> list[dict[str, Any]]:
    by_cat: dict[str, list[Any]] = {}
    for c in doc.criteria:
        by_cat.setdefault(c.category, []).append(c)
    rows = []
    for cat, crits in by_cat.items():
        oldest = min(crits, key=lambda c: c.source.retrievedAt)
        batch = max(c.batch for c in crits)
        kinds = sorted({c.kind for c in crits})
        verified = all(c.verified for c in crits)
        stale = batch_is_stale(batch, doc.admissionBatch) or source_is_stale(
            oldest.source.retrievedAt, today, doc.staleAfterDays)
        notes = sorted({c.note.strip() for c in crits if not c.verified and c.note})
        notes = [n for n in notes if not any(o != n and o.startswith(n) for o in notes)]  # keep the fuller note
        value = f"{'/'.join(kinds)} {batch}: " + "; ".join(
            f"{_criterion_label(c)} {_criterion_figure(c)}" for c in crits)
        rows.append(_row(f"criteria:{cat}", value, verified, crits[0].source.url, oldest.source.retrievedAt, stale,
                         " | ".join(notes) or None))
    return rows


def _profile_source(profile: dict[str, Any], url: str | None) -> str | None:
    for s in profile.get("sources") or []:
        if url and s.get("url") == url:
            return s.get("retrievedAt")
    return None


def _profile_rows(entry: RosterEntry, doc: AdmissionCriteria, data_dir: Path, today: dt.date) -> list[dict[str, Any]]:
    stale_days = doc.staleAfterDays
    if entry.segment == "iim":
        path = data_dir / "programs" / f"{entry.slug}.json"
        prog_doc = _read(path)
        prog = (prog_doc or {}).get("programs", [None])[0] if prog_doc and prog_doc.get("programs") else None
        rows = []
        for field, key, src_key, year_key in (("fee", "feeTotal", "feeSource", None),
                                              ("medianSalary", "medianSalary", "salarySource", "medianSalaryYear")):
            value = prog.get(key) if prog else None
            src = prog.get(src_key) if prog else None
            if value is None or not src:
                rows.append(_row(field, value, False, None, None, False,
                                 f"No {field} held in the IIM's data/mba/programs/ file."))
                continue
            year = prog.get(year_key) if year_key else src.get("year")
            verified = src.get("kind") == "official" and bool((src.get("quote") or "").strip())
            rows.append(_row(field, f"{value} ({year})" if year else value, verified, src.get("url"),
                             src.get("retrievedAt"), source_is_stale(src.get("retrievedAt"), today, stale_days),
                             None if verified else "Source has no verbatim quote."))
        rows.append(_row("deadline", None, False, None, None, False,
                         "No application deadline held (data/mba/programs/ files carry no key dates)."))
        return rows
    if entry.profileSlug is None:
        note = f"No college profile (data/mba/colleges/{entry.slug}.json) held."
        return [_row(f, None, False, None, None, False, note) for f in ("fee", "medianSalary", "deadline")]
    profile = _read(data_dir / "colleges" / f"{entry.profileSlug}.json") or {}
    prog = (profile.get("programs") or [{}])[0]
    srcs = prog.get("sources") or {}
    key_dates = profile.get("keyDates") or {}
    items = (
        ("fee", prog.get("feeTotal"), prog.get("feeYear"), srcs.get("fee")),
        ("medianSalary", prog.get("medianSalary"), prog.get("salaryYear"), srcs.get("salary")),
        ("deadline", key_dates.get("applicationDeadline"), None, key_dates.get("source")),
    )
    rows = []
    for field, value, year, url in items:
        if value is None:
            rows.append(_row(field, None, False, url, None, False, f"No {field} in the college profile."))
            continue
        retrieved = _profile_source(profile, url)
        verified = bool(url) and url.startswith("https://") and retrieved is not None
        note = None if verified else ("Source URL is not listed in the profile's sources." if url
                                      else "No source URL for this figure.")
        rows.append(_row(field, f"{value} ({year})" if year else value, verified, url, retrieved,
                         source_is_stale(retrieved, today, stale_days), note))
    return rows


def college_fields(entry: RosterEntry, doc: AdmissionCriteria, data_dir: Path, today: dt.date) -> list[dict[str, Any]]:
    src = doc.acceptsCatSource
    rows = [_row("acceptsCat", doc.acceptsCat, doc.acceptsCat is not None, src.url if src else None,
                 src.retrievedAt if src else None,
                 source_is_stale(src.retrievedAt if src else None, today, doc.staleAfterDays),
                 None if doc.acceptsCat is not None else (doc.noCutoffReason or "Whether CAT is accepted is not known."))]
    rows += _criteria_rows(doc, today)
    acad = doc.academicMinimums
    if acad is None:
        rows.append(_row("academicMinimums", None, False, None, None, False, "No academic minimums held."))
    else:
        has_quote = bool((acad.quote or "").strip())
        rows.append(_row("academicMinimums", acad.graduationPct, has_quote, acad.source.url, acad.source.retrievedAt,
                         source_is_stale(acad.source.retrievedAt, today, doc.staleAfterDays),
                         None if has_quote else "No verbatim quote of the academic rule held."))
    rows += _profile_rows(entry, doc, data_dir, today)
    return rows


def criteria_batch(doc: AdmissionCriteria) -> str | None:
    return max((c.batch for c in doc.criteria), default=None)


def decide_status(doc: AdmissionCriteria, fields: list[dict[str, Any]]) -> str:
    """The status rules of the module docstring."""
    batch = criteria_batch(doc)
    if batch_is_stale(batch, doc.admissionBatch) or any(f["stale"] for f in fields):
        return "stale"
    current = batch == doc.admissionBatch
    no_criteria_sourced = not doc.criteria and bool(doc.noCutoffReason) and doc.acceptsCatSource is not None
    if doc.acceptsCat is not None and all(c.verified for c in doc.criteria) and (current or no_criteria_sourced):
        return "verified"
    return "partial" if any(f["verified"] for f in fields) else "not_verified"


def history_files(entry: RosterEntry, data_dir: Path) -> list[Path]:
    files = [data_dir / "admission-criteria" / f"{entry.slug}.json"]
    if entry.segment == "iim":
        files.append(data_dir / "programs" / f"{entry.slug}.json")
    elif entry.profileSlug:
        files.append(data_dir / "colleges" / f"{entry.profileSlug}.json")
    return files


def git_history(files: list[Path], root: Path = ROOT) -> list[dict[str, str]]:
    rel = []
    for f in files:
        try:
            rel.append(f.resolve().relative_to(root).as_posix())
        except ValueError:
            continue
    if not rel:
        return []
    try:
        out = subprocess.run(["git", "log", "--format=%h|%ad|%s", "--date=short", "-n", "5", "--", *rel],
                             cwd=root, capture_output=True, text=True, encoding="utf-8", check=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    hist = []
    for line in out.splitlines():
        parts = line.split("|", 2)
        if len(parts) == 3:
            hist.append({"commit": parts[0], "date": parts[1], "subject": parts[2]})
    return hist


def build_college(entry: RosterEntry, doc: AdmissionCriteria, data_dir: Path, today: dt.date,
                  with_history: bool = True) -> dict[str, Any]:
    fields = college_fields(entry, doc, data_dir, today)
    return {
        "slug": doc.slug, "name": doc.name, "segment": doc.segment, "admissionBatch": doc.admissionBatch,
        "criteriaBatch": criteria_batch(doc), "acceptsCat": doc.acceptsCat, "status": decide_status(doc, fields),
        "fields": fields,
        "history": git_history(history_files(entry, data_dir)) if with_history else [],
    }


# ---------------------------------------------------------------- conflicts
def _norm_profile_category(raw: str) -> list[tuple[str, bool, str | None]] | None:
    """Profile officialCutoffs category -> criteria keys (category, pwd, gender); None if not understood."""
    text = raw.strip()
    gender = None
    suffix = "(additional women category)"
    if text.lower().endswith(suffix):
        gender, text = "Female", text[: -len(suffix)].strip()
    t = text.upper()
    mapping = {"GENERAL": ["General"], "GEN": ["General"], "GN": ["General"], "GN/EWS": ["General", "EWS"],
               "EWS": ["EWS"], "OBC": ["NC-OBC"], "OBC-NC": ["NC-OBC"], "NC-OBC": ["NC-OBC"], "SC": ["SC"],
               "ST": ["ST"], "ALL": ["All"]}
    if t in ("PWD", "PWBD"):
        return [("All", True, gender)]
    if t not in mapping:
        return None
    return [(c, False, gender) for c in mapping[t]]


def _crit_key(c: Any) -> tuple[str, bool, str | None]:
    return (c.category, bool(c.pwd), c.gender)


def _compatible(a: str, b: str) -> bool:
    return {a, b} == {"All", "General"}


def _conflict(slug: str, kind: str, file: str, detail: str) -> dict[str, str]:
    return {"slug": slug, "kind": kind, "file": file, "detail": detail}


def _programs_conflicts(entry: RosterEntry, doc: AdmissionCriteria, data_dir: Path) -> list[dict[str, str]]:
    rel = f"data/mba/programs/{entry.slug}.json"
    prog = _read(data_dir / "programs" / f"{entry.slug}.json")
    if prog is None:
        return [_conflict(entry.slug, "missing_file", rel, "IIM has no programs/ file.")]
    rows = [r for r in prog.get("cutoffs", []) if r.get("programCode") is None]
    out = []
    if not rows:
        if any(c.kind in PERCENTILE_KINDS for c in doc.criteria):
            out.append(_conflict(entry.slug, "missing_in_other", rel,
                                 "Criteria hold percentile minimums; programs/ holds none (POST /eligibility shows unknown)."))
        return out
    latest = max(r["policyBatch"] for r in rows)
    pct = [c for c in doc.criteria if c.kind in PERCENTILE_KINDS]
    latest_rows = [r for r in rows if r["policyBatch"] == latest]
    if all(r.get("noPercentileMinimum") for r in latest_rows):
        # programs/ says the latest policy sets no percentile minimum (POST /eligibility shows meets_minimum).
        if pct:
            out.append(_conflict(entry.slug, "missing_in_other", rel,
                                 f"Criteria hold percentile minimums; programs/ says the {latest} policy sets none."))
        elif criteria_batch(doc) != latest:
            out.append(_conflict(entry.slug, "batch_difference", rel,
                                 f"programs/ says the {latest} policy sets no percentile minimum; criteria are for "
                                 f"{criteria_batch(doc)}."))
        return out
    if not pct:
        out.append(_conflict(entry.slug, "batch_difference", rel,
                             f"programs/ holds {latest} minimums (used by POST /eligibility); criteria say "
                             f"{', '.join(sorted({_criterion_figure(c) for c in doc.criteria})) or 'nothing'} for "
                             f"{criteria_batch(doc)}."))
        return out
    expected = {(r["policyBatch"], r["category"], bool(r.get("pwd")), r.get("gender"), r.get("minWorkExMonths")):
                (r.get("overall"), r.get("varc"), r.get("dilr"), r.get("qa")) for r in rows if r["policyBatch"] == latest}
    got = {(c.batch, c.category, bool(c.pwd), c.gender, c.minWorkExMonths): (c.overall, c.varc, c.dilr, c.qa)
           for c in pct}
    for key in sorted(set(expected) | set(got), key=str):
        e, g = expected.get(key), got.get(key)
        label = f"{key[0]} {key[1]}{' PwD' if key[2] else ''}{' ' + key[3] if key[3] else ''}" + (
            f" {key[4]}+ months" if key[4] else "")
        if e is None:
            out.append(_conflict(entry.slug, "missing_in_other", rel, f"{label}: in criteria, not in programs/ ({latest})."))
        elif g is None:
            out.append(_conflict(entry.slug, "missing_in_criteria", rel, f"{label}: in programs/, not in criteria."))
        elif tuple(None if v is None else float(v) for v in e) != tuple(None if v is None else float(v) for v in g):
            out.append(_conflict(entry.slug, "figure_mismatch", rel,
                                 f"{label}: criteria {'/'.join(_num(v) for v in g)} vs programs/ "
                                 f"{'/'.join(_num(v) for v in e)} (overall/VARC/DILR/QA)."))
    return out


def _cat_cutoffs_conflicts(entry: RosterEntry, doc: AdmissionCriteria, data_dir: Path) -> list[dict[str, str]]:
    name = CAT_CUTOFF_FILE.get(entry.slug, entry.slug)
    rel = f"data/mba/cat-cutoffs/{name}.json"
    data = _read(data_dir / "cat-cutoffs" / f"{name}.json")
    if data is None:
        return []
    out = []
    rows = data.get("cutoffs") or []

    def key(r: dict[str, Any]) -> tuple[str, bool]:
        return ("All", True) if r["category"] == "PwD" else (r["category"], False)

    pct = [c for c in doc.criteria if c.kind in PERCENTILE_KINDS]
    if not pct and rows:
        out.append(_conflict(entry.slug, "missing_in_criteria", rel,
                             f"cat-cutoffs holds {len(rows)} CAT figure(s) ({', '.join(sorted({r['batch'] for r in rows}))}); "
                             "criteria hold no percentile figure."))
        return out
    batches = {c.batch for c in pct}
    for c in pct:
        ck = (c.category, bool(c.pwd))
        same = [r for r in rows if r["batch"] == c.batch and key(r) == ck]
        compat = [r for r in rows if r["batch"] == c.batch and key(r)[1] == ck[1] and _compatible(key(r)[0], ck[0])]
        r = (same or compat or [None])[0]
        if r is None:
            continue
        label = f"{c.batch} {_criterion_label(c)}"
        if not same:
            out.append(_conflict(entry.slug, "category_mismatch", rel,
                                 f"{label}: criteria say category {c.category!r}, cat-cutoffs says {r['category']!r}."))
        fig_c = tuple(None if v is None else float(v) for v in (c.overall, c.varc, c.dilr, c.qa))
        fig_r = tuple(None if r.get(a) is None else float(r[a]) for a in ("overall", "varc", "dilr", "qa"))
        if fig_c != fig_r:
            out.append(_conflict(entry.slug, "figure_mismatch", rel,
                                 f"{label}: criteria {'/'.join(_num(v) for v in fig_c)} vs cat-cutoffs "
                                 f"{'/'.join(_num(v) for v in fig_r)} (overall/VARC/DILR/QA)."))
    crit_keys = {(c.batch, c.category, bool(c.pwd)) for c in pct}
    for r in rows:
        if r["batch"] not in batches:
            continue
        cat, pwd = key(r)
        if (r["batch"], cat, pwd) in crit_keys or any(
                b == r["batch"] and p == pwd and _compatible(k, cat) for b, k, p in crit_keys):
            continue
        out.append(_conflict(entry.slug, "missing_in_criteria", rel,
                             f"{r['batch']} {r['category']}: overall {_num(r.get('overall'))} in cat-cutoffs, not in criteria."))
    return out


def _profile_conflicts(entry: RosterEntry, doc: AdmissionCriteria, data_dir: Path) -> list[dict[str, str]]:
    if not entry.profileSlug:
        return []
    rel = f"data/mba/colleges/{entry.profileSlug}.json"
    profile = _read(data_dir / "colleges" / f"{entry.profileSlug}.json")
    if profile is None:
        return [_conflict(entry.slug, "missing_file", rel, "Roster names a profile that does not exist.")]
    out = []
    progs = profile.get("programs") or []
    exams = [e.upper() for e in (progs[0].get("examsAccepted") or [])] if progs else []
    if doc.acceptsCat is True and exams and not any(e.startswith("CAT") for e in exams):
        out.append(_conflict(entry.slug, "accepts_cat_mismatch", rel,
                             f"criteria say CAT is accepted; profile examsAccepted is {exams}."))
    if doc.acceptsCat is False and any(e.startswith("CAT") for e in exams):
        out.append(_conflict(entry.slug, "accepts_cat_mismatch", rel, "criteria say CAT is not accepted; profile lists CAT."))
    cat_rows = [r for r in profile.get("officialCutoffs") or [] if (r.get("exam") or "").upper() == "CAT"]
    figs = [c for c in doc.criteria if c.kind in (*PERCENTILE_KINDS, "composite_cutoff")]
    if not figs:
        if cat_rows:
            out.append(_conflict(entry.slug, "missing_in_criteria", rel,
                                 f"profile holds {len(cat_rows)} CAT cut-off(s); criteria hold no figure "
                                 f"({doc.noCutoffReason or 'no reason'})."))
        return out
    batches = {c.batch for c in figs}
    parsed = []
    for r in cat_rows:
        if r.get("batch") not in batches:
            continue
        keys = _norm_profile_category(r.get("category") or "")
        if keys is None:
            out.append(_conflict(entry.slug, "unmapped_category", rel,
                                 f"{r.get('batch')} profile category {r.get('category')!r} has no criteria equivalent."))
            continue
        parsed.append((r, keys))
    matched_rows: set[int] = set()
    for c in figs:
        ck = _crit_key(c)
        exact = [(i, r) for i, (r, keys) in enumerate(parsed) if r["batch"] == c.batch and ck in keys]
        compat = [(i, r) for i, (r, keys) in enumerate(parsed) if r["batch"] == c.batch and any(
            k[1] == ck[1] and k[2] == ck[2] and _compatible(k[0], ck[0]) for k in keys)]
        hit = (exact or compat or [None])[0]
        label = f"{c.batch} {_criterion_label(c)}"
        if hit is None:
            out.append(_conflict(entry.slug, "missing_in_other", rel, f"{label}: in criteria, not in profile officialCutoffs."))
            continue
        i, r = hit
        matched_rows.add(i)
        if not exact:
            out.append(_conflict(entry.slug, "category_mismatch", rel,
                                 f"{label}: criteria say category {c.category!r}, profile says {r['category']!r}."))
        sect = r.get("sectional") or {}
        if c.kind == "composite_cutoff":
            if r.get("overall") is None or float(r["overall"]) != float(c.value):
                out.append(_conflict(entry.slug, "figure_mismatch", rel,
                                     f"{label}: criteria composite {_num(c.value)} vs profile {_num(r.get('overall'))}."))
            continue
        fig_c = tuple(None if v is None else float(v) for v in (c.overall, c.varc, c.dilr, c.qa))
        fig_r = tuple(None if v is None else float(v)
                      for v in (r.get("overall"), sect.get("VARC"), sect.get("DILR"), sect.get("QA")))
        if fig_c != fig_r:
            out.append(_conflict(entry.slug, "figure_mismatch", rel,
                                 f"{label}: criteria {'/'.join(_num(v) for v in fig_c)} vs profile "
                                 f"{'/'.join(_num(v) for v in fig_r)} (overall/VARC/DILR/QA)."))
    for i, (r, _keys) in enumerate(parsed):
        if i not in matched_rows:
            out.append(_conflict(entry.slug, "missing_in_criteria", rel,
                                 f"{r['batch']} {r['category']}: {_num(r.get('overall'))} in profile, not in criteria."))
    return out


def find_conflicts(roster: list[RosterEntry], docs: dict[str, AdmissionCriteria], data_dir: Path = DATA_DIR
                   ) -> list[dict[str, str]]:
    out = []
    for e in roster:
        doc = docs[e.slug]
        if e.segment == "iim":
            out += _programs_conflicts(e, doc, data_dir)
        out += _cat_cutoffs_conflicts(e, doc, data_dir)
        out += _profile_conflicts(e, doc, data_dir)
    return out


# ---------------------------------------------------------------- boundary checks
_SOURCE = {"kind": "official", "title": "boundary check", "url": "https://example.invalid/", "retrievedAt": "2026-01-01"}


def _evaluate(c: Any, values: dict[str, float | None]) -> dict[str, Any]:
    category = "General" if c.category == "All" else c.category
    record = {"policyBatch": c.batch, "category": category, "pwd": bool(c.pwd), "gender": c.gender,
              "minWorkExMonths": c.minWorkExMonths, "overall": c.overall, "varc": c.varc, "dilr": c.dilr,
              "qa": c.qa, "source": _SOURCE}
    cutoffs = [record]
    if c.minWorkExMonths is not None:  # the model needs an unconditional record; a stricter one (100) proves
        cutoffs.append({**record, "minWorkExMonths": None,  # the work-experience record is the one applied
                        **{a: (100.0 if record[a] is not None else None) for a, _ in SECTIONS}})
    inst = InstituteRecord.model_validate({"slug": "boundary-check", "name": "Boundary check", "shortName": "BC",
                                           "cutoffs": cutoffs})
    body = EligibilityInput(category=category, pwd=bool(c.pwd), gender=c.gender, workExMonths=c.minWorkExMonths,
                            overall=values["overall"] if values["overall"] is not None else 100.0,
                            varc=values["varc"], dilr=values["dilr"], qa=values["qa"])
    (result,) = evaluate_institute(inst, body)
    return result


def run_boundary_checks(docs: dict[str, AdmissionCriteria]) -> dict[str, Any]:
    """Equal to every minimum passes; each minimum minus 0.01 fails on that section (POST /eligibility code)."""
    criteria = checks = skipped = 0
    failures: list[dict[str, Any]] = []
    for slug in sorted(docs):
        for c in docs[slug].criteria:
            if c.kind != "min_percentile":
                continue
            criteria += 1
            label = f"{c.batch} {_criterion_label(c)}"
            at_min = {attr: getattr(c, attr) for attr, _ in SECTIONS}
            res = _evaluate(c, at_min)
            checks += 1
            if res["status"] != "meets_minimum":
                failures.append({"slug": slug, "criterion": label, "case": "equal to every minimum",
                                 "expected": "meets_minimum", "got": res["status"]})
            for attr, section in SECTIONS:
                minimum = getattr(c, attr)
                if minimum is None:
                    continue
                below = round(minimum - STEP, 2)
                if below < 0:
                    skipped += 1
                    continue
                res = _evaluate(c, {**at_min, attr: below})
                checks += 1
                if res["status"] != "below_minimum" or res["failedOn"] != [section]:
                    failures.append({"slug": slug, "criterion": label, "case": f"{section} = {below}",
                                     "expected": f"below_minimum on {section}",
                                     "got": f"{res['status']} {res['failedOn']}"})
    return {"criteria": criteria, "checks": checks, "skipped": skipped, "failures": failures}


# ---------------------------------------------------------------- build + report
def build(date: str, data_dir: Path = DATA_DIR, with_history: bool = True) -> dict[str, Any]:
    today = dt.date.fromisoformat(date)
    roster = sorted(load_roster(data_dir / "predictor-roster.json"), key=lambda e: e.displayOrder)
    docs = load_all(data_dir / "admission-criteria")
    colleges = [build_college(e, docs[e.slug], data_dir, today, with_history) for e in roster]
    fields = [f for c in colleges for f in c["fields"]]
    by_status = Counter(c["status"] for c in colleges)
    by_segment = Counter(c["segment"] for c in colleges)
    conflicts = find_conflicts(roster, docs, data_dir)
    boundary = run_boundary_checks(docs)
    return {
        "generatedAt": date,
        "currentAdmissionBatch": ADMISSION_BATCH,
        "colleges": colleges,
        "summary": {
            "total": len(colleges),
            "byStatus": {s: by_status.get(s, 0) for s in STATUSES},
            "bySegment": {s: by_segment.get(s, 0) for s in SEGMENTS},
            "staleCount": sum(1 for f in fields if f["stale"]),
            "notVerifiedCount": sum(1 for f in fields if not f["verified"]),
            "conflictCount": len(conflicts),
            "boundaryFailures": len(boundary["failures"]),
        },
        "conflicts": conflicts,
        "boundaryChecks": boundary,
    }


def _md(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def render_report(data: dict[str, Any]) -> str:
    s = data["summary"]
    cols = data["colleges"]
    lines = [
        f"# CAT College Predictor 2.0 — accuracy report, {data['generatedAt']}",
        "",
        f"Generated by `scripts/mba/build_verification.py --date {data['generatedAt']}` from data/mba/predictor-roster.json, "
        "data/mba/admission-criteria/, data/mba/colleges/, data/mba/programs/ and data/mba/cat-cutoffs/. "
        f"Admission batch: **{data['currentAdmissionBatch']}**. Status rules: see the script's docstring.",
        "",
        "## Coverage",
        "",
        f"Roster: **{s['total']}** colleges.",
        "",
        "| Segment | Colleges | With criteria | No cut-off published | With profile (colleges/ or programs/) |",
        "|---|---|---|---|---|",
    ]
    for seg in SEGMENTS:
        seg_cols = [c for c in cols if c["segment"] == seg]
        with_crit = sum(1 for c in seg_cols if c["criteriaBatch"] is not None)
        with_prof = sum(1 for c in seg_cols if not any((f["note"] or "").startswith("No college profile")
                                                       for f in c["fields"]))
        lines.append(f"| {seg} | {len(seg_cols)} | {with_crit} | {len(seg_cols) - with_crit} | {with_prof} |")
    lines += ["", "## Status", "",
              " · ".join(f"{k}: **{v}**" for k, v in s["byStatus"].items())
              + f" · stale items: {s['staleCount']} · unverified items: {s['notVerifiedCount']}", "",
              "| College | Segment | Status | Criteria batch | Accepts CAT | Verified items | Stale items |",
              "|---|---|---|---|---|---|---|"]
    for c in cols:
        n_ver = sum(1 for f in c["fields"] if f["verified"])
        n_stale = sum(1 for f in c["fields"] if f["stale"])
        accepts = {True: "yes", False: "no", None: "unknown"}[c["acceptsCat"]]
        lines.append(f"| {_md(c['name'])} (`{c['slug']}`) | {c['segment']} | {c['status']} | {c['criteriaBatch'] or '-'} "
                     f"| {accepts} | {n_ver}/{len(c['fields'])} | {n_stale} |")
    older = [c for c in cols if c["criteriaBatch"] and c["criteriaBatch"] != c["admissionBatch"]]
    lines += ["", "## Criteria from an older batch", ""]
    if older:
        lines += ["| College | Criteria batch | Too old (stale)? |", "|---|---|---|"]
        lines += [f"| `{c['slug']}` | {c['criteriaBatch']} | {'yes' if batch_is_stale(c['criteriaBatch']) else 'no'} |"
                  for c in older]
    else:
        lines.append("None.")
    lines += ["", "## Unverified items", "",
              "Criteria, acceptsCat and academic-minimum items that are not verified, with the note held in the data.",
              "", "| College | Item | Note |", "|---|---|---|"]
    no_profile: list[str] = []
    profile_gaps: dict[tuple[str, str], list[str]] = {}
    for c in cols:
        for f in c["fields"]:
            if f["verified"]:
                continue
            if f["field"] in ("fee", "medianSalary", "deadline"):
                if f["note"] and f["note"].startswith("No college profile"):
                    if c["slug"] not in no_profile:
                        no_profile.append(c["slug"])
                else:
                    profile_gaps.setdefault((f["field"], f["note"] or "-"), []).append(c["slug"])
                continue
            lines.append(f"| `{c['slug']}` | {f['field']} | {_md(f['note'] or '-')} |")
    lines += ["", "Profile items (fee, median salary, deadline) not verified:", ""]
    lines += [f"- {field}: {note} ({len(slugs)}): " + ", ".join(f"`{x}`" for x in slugs)
              for (field, note), slugs in profile_gaps.items()] or ["- none"]
    lines += ["", f"No college profile held ({len(no_profile)}): " + (", ".join(f"`{x}`" for x in no_profile) or "none")
              + "."]
    lines += ["", "## Cross-file conflicts", ""]
    if data["conflicts"]:
        lines += ["| College | Kind | File | Detail |", "|---|---|---|---|"]
        lines += [f"| `{x['slug']}` | {x['kind']} | {x['file']} | {_md(x['detail'])} |" for x in data["conflicts"]]
    else:
        lines.append("None found.")
    b = data["boundaryChecks"]
    lines += ["", "## Boundary checks", "",
              f"{b['criteria']} `min_percentile` criteria, {b['checks']} checks through `api.mba.programs.evaluate_institute` "
              f"(equal to the minimum passes; minimum − 0.01 fails on that section), {b['skipped']} skipped "
              f"(minimum below 0.01): **{len(b['failures'])} failure(s)**."]
    if b["failures"]:
        lines += ["", "| College | Criterion | Case | Expected | Got |", "|---|---|---|---|---|"]
        lines += [f"| `{x['slug']}` | {_md(x['criterion'])} | {x['case']} | {x['expected']} | {_md(x['got'])} |"
                  for x in b["failures"]]
    return "\n".join(lines) + "\n"


def write_outputs(data: dict[str, Any], out: Path, report_dir: Path | None) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    if report_dir is not None:
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / f"mba-accuracy-{data['generatedAt']}.md").write_text(render_report(data), encoding="utf-8", newline="\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--date", default=dt.date.today().isoformat(), help="generatedAt and staleness date (YYYY-MM-DD)")
    ap.add_argument("--out", type=Path, default=OUT_PATH)
    ap.add_argument("--report-dir", type=Path, default=REPORT_DIR)
    ap.add_argument("--no-report", action="store_true")
    ap.add_argument("--no-history", action="store_true", help="skip git log (history = [])")
    args = ap.parse_args(argv)
    dt.date.fromisoformat(args.date)
    data = build(args.date, with_history=not args.no_history)
    write_outputs(data, args.out, None if args.no_report else args.report_dir)
    s = data["summary"]
    print(f"{s['total']} colleges: {s['byStatus']}; {s['conflictCount']} conflicts; "
          f"{s['boundaryFailures']} boundary failures -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
