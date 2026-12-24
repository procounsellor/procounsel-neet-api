"""Write the form choices and a sample cut-off table of every exam predictor for the website.

    python -m scripts.export_exam_predictors ../Website/src/data/examPredictors

The website prerenders from these files; the predictions themselves always come from the API. Run it whenever a
file in ``data/reference/exam-cutoffs`` changes.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

from fastapi import Response

from api.exam_predictors import EXAMS, category_rows, load_exam, options

TOP = 12
# Exams whose courses or seat types have figures that can't be compared: what the sample table shows.
TOP_ONLY = {"mh-cet-law": {"course": "(5 years)", "quota": "Maharashtra"},
            "cuet-ug": {"university": "Delhi University"},
            "cuet-pg": {"university": "Delhi University", "quota": "Open to all candidates"}}
MAIN_SCALE = {"gmat": 805}  # the current GMAT (Focus Edition)


def default_category(names: list[str]) -> str:
    return next((n for n in ("General", "OPEN", "Open", "Unreserved", "UR", "All categories") if n in names), names[0])


def top_rows(exam: str, category: str) -> list[dict]:
    """The hardest seat to get at each college, for students with no reservation."""
    data = load_exam(exam)
    only = TOP_ONLY.get(exam, {})
    rows = [r for r in category_rows(data, category) if r["category"] == category
            and all(value in (r.get(field) or "") for field, value in only.items())
            and not (data.get("quotaRule") == "domicile" and r.get("quota"))
            and not (r.get("gender") or "").lower().startswith("female")]
    if data["metric"] == "score":  # one maximum, so the figures in the table can be compared
        common = MAIN_SCALE.get(exam) or Counter(r["maxScore"] for r in rows).most_common(1)[0][0]
        rows = [r for r in rows if r["maxScore"] == common]
    rows.sort(key=lambda r: r["cutoff"], reverse=data["metric"] != "rank")
    best: dict[str, dict] = {}
    for row in rows:
        best.setdefault(row["college"], row)
    return [{k: r.get(k) for k in ("college", "city", "course", "cutoff", "maxScore", "kind")} for r in list(best.values())[:TOP]]


def main() -> None:
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    for exam in EXAMS:
        data = options(exam, Response())
        category = default_category(data["categories"][""])
        kinds = sorted({r["kind"] for r in load_exam(exam)["rows"]})
        data |= {"defaultCategory": category, "kinds": kinds, "mixedYears": any(r.get("year") for r in load_exam(exam)["rows"]), "top": top_rows(exam, category)}
        for unused in ("states",):
            data.pop(unused)
        path = out / f"{exam}.json"
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(exam, path.stat().st_size, "bytes; default category", category)


if __name__ == "__main__":
    main()
