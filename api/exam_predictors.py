"""College predictors for every exam with a file in ``data/reference/exam-cutoffs`` (format: README.md there).

One engine for all of them: a row is a published cut-off, and the student's rank, percentile or score is compared
with it. Nothing is estimated; the band only says how far the student is from last cycle's figure.
"""

from __future__ import annotations

import json
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

DATA_DIR = Path(__file__).resolve().parents[1] / "data" / "reference" / "exam-cutoffs"
EXAMS = tuple(sorted(p.stem for p in DATA_DIR.glob("*.json")))
CACHE = "public, max-age=300, s-maxage=86400, stale-while-revalidate=604800"

router = APIRouter(prefix="/api/v1/exam-predictors", tags=["Exam predictors"])


@lru_cache(maxsize=None)
def load_exam(exam: str) -> dict[str, Any]:
    data = json.loads((DATA_DIR / f"{exam}.json").read_text(encoding="utf-8"))
    for row in data["rows"]:
        if data["metric"] == "score":
            row["maxScore"] = row.get("maxScore") or data["maxScore"]
    return data


def exam_or_404(exam: str) -> dict[str, Any]:
    if exam not in EXAMS:
        raise HTTPException(404, "No predictor for this exam.")
    return load_exam(exam)


def distance(metric: str, value: float, cutoff: float) -> float:
    """How far the student is from the cut-off: 1 = exactly on it, below 1 = better, above 1 = worse."""
    if metric == "rank":
        return value / cutoff
    if metric == "percentile":  # compared as shares of candidates ahead, so 99.5 vs 99 counts as a big gap
        return max(100 - value, 0.001) / max(100 - cutoff, 0.001)
    return cutoff / value if value > 0 else float("inf")


# (High up to, Medium up to, Low up to). Medium starts just inside the cut-off: these move every year.
BANDS = {"rank": (0.9, 1.0, 1.15), "percentile": (0.9, 1.0, 1.15), "score": (0.98, 1.0, 1.03)}
RESERVED = "Reserved category"
ORDER = {"High": 0, "Medium": 1, "Low": 2}


def chance(metric: str, kind: str, value: float, cutoff: float) -> str | None:
    gap = distance(metric, value, cutoff)
    high, medium, low = BANDS[metric]
    if kind == "minimum":  # a published floor: met or not, never a probability
        return "Eligible" if gap <= 1 else None
    if gap <= high:
        return "High"
    if gap <= medium:
        return "Medium"
    return "Low" if gap <= low else None


class PredictRequest(BaseModel):
    value: float = Field(gt=0, le=5_000_000, description="Rank, percentile or score, per the exam's metric")
    max_score: float | None = Field(default=None, gt=0, description="Score exams: what the score is out of")
    category: str = Field(max_length=120)
    course: str | None = Field(default=None, max_length=300, description="Course name or part of it")
    state: str | None = Field(default=None, max_length=80)
    quota: str | None = Field(default=None, max_length=200)
    university: str | None = Field(default=None, max_length=120, description="CUET: the university applied to")
    gender: Literal["Female", "Male"] | None = None
    limit: int = Field(default=100, ge=1, le=500)


def seat_open(data: dict[str, Any], row: dict[str, Any], quota: str | None, gender: str | None) -> bool:
    """Whether this student may take the row's seat.

    Quota: ``quotaRule: "domicile"`` files name a state in ``quota``; those seats need that state chosen, seats
    without one are open to all. Elsewhere quota is a plain filter. Gender: a women's (or men's) seat needs that
    gender chosen; every other seat is open to all.
    """
    seat_quota = row.get("quota")
    own = data.get("ownStudentQuotas")
    if own is not None:  # ``quota`` is the university the student studies at now
        rule = own.get(seat_quota, {})
        if ("only" in rule and rule["only"] != quota) or ("not" in rule and rule["not"] == quota):
            return False
        quota = None
    if data.get("quotaRule") == "domicile":
        if seat_quota and seat_quota != quota:
            return False
    elif quota and seat_quota != quota:
        return False
    seat_gender = (row.get("gender") or "").lower()
    if seat_gender.startswith("female"):
        return gender == "Female"
    if seat_gender.startswith("male"):
        return gender == "Male"
    return True


def category_rows(data: dict[str, Any], category: str) -> list[dict[str, Any]]:
    """The rows a student of this category is compared with.

    ``categoryRule: "generalForAll"`` files hold institutes that publish one figure for everyone (stored as General)
    or one for all reserved categories: a course with no figure for the student's own category uses those.
    """
    if data.get("categoryRule") != "generalForAll":
        return [r for r in data["rows"] if r["category"] == category]
    order = [category] + ([RESERVED] if category in ("OBC", "SC", "ST") else []) + ["General"]
    seats: dict[tuple[Any, ...], dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for r in data["rows"]:
        seats[(r["college"], r["course"], r.get("maxScore"), r.get("quota"))][r["category"]].append(r)
    return [r for by in seats.values() for r in next((by[c] for c in order if c in by), [])]


def _distinct(rows: list[dict[str, Any]], field: str) -> list[str]:
    return sorted({r[field] for r in rows if r.get(field)})


@router.get("", summary="Exams that have a predictor")
def exams(response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = CACHE
    return {"exams": [{"exam": e, "metric": d["metric"], "year": d["year"], "round": d["round"], "rows": len(d["rows"])}
                      for e in EXAMS for d in (load_exam(e),)]}


@router.get("/{exam}/options", summary="Form choices, coverage and sources of one exam")
def options(exam: str, response: Response) -> dict[str, Any]:
    data = exam_or_404(exam)
    rows = data["rows"]
    domicile = data.get("quotaRule") == "domicile"
    by_quota: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        if data.get("categoryRule") == "generalForAll" and row["category"] == RESERVED:
            continue  # used for OBC, SC and ST; not a category a student picks
        by_quota[(row.get("quota") or "") if domicile else ""].add(row["category"])
    response.headers["Cache-Control"] = CACHE
    return {
        **{k: data.get(k) for k in ("exam", "metric", "year", "round", "retrievedAt", "sources", "notes")},
        "maxScores": sorted({r["maxScore"] for r in rows}) if data["metric"] == "score" else [],
        "domicile": domicile,
        # "" = open to everyone; with a home state chosen, that state's list is added to it.
        "categories": {quota: sorted(names) for quota, names in sorted(by_quota.items())},
        # Scores of different universities add up different papers, so the student picks one university first.
        "universities": {u: sorted({r["maxScore"] for r in rows if r.get("university") == u}, reverse=True)
                         for u in dict.fromkeys(r["university"] for r in rows if r.get("university"))},
        "courses": _distinct(rows, "course"),
        "states": _distinct(rows, "state"),
        "quotas": _distinct(rows, "quota"),
        "byGender": any((r.get("gender") or "").lower().startswith(("female", "male")) for r in rows),
        "colleges": len({r["college"] for r in rows}),
        "rows": len(rows),
    }


@router.post("/{exam}/predict", summary="Colleges whose published cut-off the student reaches")
def predict(exam: str, body: PredictRequest) -> dict[str, Any]:
    data = exam_or_404(exam)
    metric = data["metric"]
    if metric == "percentile" and body.value > 100:
        raise HTTPException(400, "Enter a percentile between 0 and 100.")
    if metric == "rank" and body.value != int(body.value):
        raise HTTPException(400, "Enter a whole number for your rank.")
    if metric == "score":
        maxima = {r["maxScore"] for r in data["rows"] if not body.university or r.get("university") == body.university}
        if not maxima:
            raise HTTPException(400, "No cut-offs are published for this university.")
        if body.max_score is None and len(maxima) > 1:
            raise HTTPException(400, "Choose what your score is out of.")
        out_of = body.max_score or next(iter(maxima))
        if out_of not in maxima:
            raise HTTPException(400, "No cut-offs are published for this maximum score.")
        if body.value > out_of:
            raise HTTPException(400, f"Your score cannot be more than {out_of:g}.")

    wanted = (body.course or "").strip().casefold()
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in category_rows(data, body.category):
        if (metric == "score" and row["maxScore"] != out_of) or (
                body.university and row.get("university") != body.university):
            continue
        if (wanted and wanted not in row["course"].casefold()) or (body.state and row.get("state") != body.state):
            continue
        if not seat_open(data, row, body.quota, body.gender):
            continue
        band = chance(metric, row["kind"], body.value, row["cutoff"])
        if band:
            grouped[row["college"]].append({**row, "chance": band})

    hardest_first = 1 if metric == "rank" else -1
    colleges = []
    for name, rows in grouped.items():
        # Within a college: the best chance first, then the hardest seat to get.
        rows.sort(key=lambda r: (ORDER.get(r["chance"], 0), hardest_first * r["cutoff"], r["course"]))
        best = rows[0]
        colleges.append({
            "college": name, "city": best.get("city"), "state": best.get("state"), "chance": best["chance"],
            "cutoff": best["cutoff"],
            "courses": [{**{k: r.get(k) for k in ("course", "quota", "gender", "cutoff", "maxScore", "kind", "note", "chance")},
                         "year": r.get("year") or data["year"], "round": r.get("round") or data["round"],
                         "sourceUrl": data["sources"][r["source"]]["url"]} for r in rows],
        })
    colleges.sort(key=lambda c: (ORDER.get(c["chance"], 0), hardest_first * c["cutoff"], c["college"]))
    return {"exam": exam, "metric": metric, "year": data["year"], "round": data["round"],
            "total": len(colleges), "colleges": colleges[: body.limit]}
