from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from pypdf import PdfReader


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "data" / "official" / "normalized" / "state-cutoffs.json"
PARSER_VERSION = "maharashtra-cap-pdf-v2"

AUTHORITY = "State Common Entrance Test Cell, Maharashtra"

# Maharashtra CET Cell selection lists are fixed-width text. pypdf sometimes wraps one printed row
# over two text lines; the first part keeps its trailing spaces, so plain concatenation restores it.
ROW_START_RE = re.compile(r"^(?P<prefix>\s*(?P<serial>\d+)\s+(?P<air>\d+)\s+(?P<roll>\d{10})\s+(?P<form>\d{9})\s\s)")
NAME_WIDTH = 34  # name column width; the gender letter follows it
CATEGORY_WIDTH = 12  # candidate category column (social category + HA/D1/D2/D3/PWD/ORP/MKB flags)
COLLEGE_RE = re.compile(r"(?P<code>\d{4}):(?P<name>.*)$")
# Status markers on R2+ rows for candidates who hold a seat from an earlier round rather than a
# fresh allotment in this round.
CARRY_OVER_RE = re.compile(r"\s*\((?P<status>Ret\.?|No\s*Pref|No\s*Change|No)\)?\s*$")
NOT_ALLOTTED_MARKERS = ("Choice Not Available", "Disqualified")
HEADER_PREFIXES = ("-", "=", "GOVERNMENT", "State Common", "Admissions to", "PROVISIONAL", "Note:", "Updated On", "Printed On", "Legends", "I.Q.:", "F:Female")

SOCIAL = ("SOBC", "SEBC", "OBC", "EWS", "VJA", "NTB", "NTC", "NTD", "SC", "ST")
SEAT_SOCIAL = ("OPEN", "SEBC", "OBC", "EWS", "VJA", "NTB", "NTC", "NTD", "SC", "ST")
PWD_ALIASES = {"NT1": "NTB", "NT2": "NTC", "NT3": "NTD", "SEB": "SEBC"}
WOMEN_TOKEN_RE = re.compile(r"(?:EM|H)?(?:OPEN|SEBC|OBC|EWS|VJA|NTB|NTC|NTD|SC|ST)W")
CANDIDATE_FLAGS = ("PWD", "ORP-A", "ORP-B", "ORP-C", "D1", "D2", "D3", "HA", "MKB", "NRI")

# Legacy markers kept for the v1 helper below (still importable by callers).
RESERVATION_MARKERS = {
    "OPEN", "OBC", "SC", "ST", "EWS", "SEBC", "VJA", "NTB", "NTC", "NTD", "HA",
    "DEF1", "DEF2", "DEF3", "ORP-A", "ORP-B", "ORP-C",
}


def clean(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def infer_category(parts: list[str], quota: str) -> str:
    """v1 helper (candidate-category based). Kept for backward compatibility; v2 uses seat_category()."""
    for part in parts:
        token = clean(part).upper()
        if token in RESERVATION_MARKERS and token not in {"HA"}:
            return token
    quota_token = clean(quota).upper()
    for marker in sorted(RESERVATION_MARKERS, key=len, reverse=True):
        if marker != "HA" and marker in quota_token:
            return marker
    return "OPEN"


def infer_course(college_name: str, college_code: str = "") -> str:
    # MUHS/CET Cell codes: 1xxx medical colleges (MBBS), 2xxx dental colleges (BDS).
    if college_code[:1] == "2":
        return "BDS"
    if college_code[:1] == "1":
        return "MBBS"
    name = f" {college_name.upper()} "
    if "DENTAL" in name or "BDS" in name or " DC " in name:
        return "BDS"
    return "MBBS"


def source_file_label(pdf_path: Path) -> str:
    try:
        return str(pdf_path.relative_to(ROOT)).replace("\\", "/")
    except ValueError:
        return pdf_path.name


def iter_row_lines(reader: PdfReader) -> Iterator[tuple[int, str]]:
    """Yield (page number, full fixed-width row text) with wrapped rows re-joined."""
    for page_index, page in enumerate(reader.pages, start=1):
        current: str | None = None
        for line in (page.extract_text() or "").splitlines():
            if ROW_START_RE.match(line):
                if current is not None:
                    yield page_index, current
                current = line
                continue
            stripped = line.strip()
            if current is not None and stripped and not stripped.startswith(HEADER_PREFIXES) and not re.match(r"^\d\.\s", stripped):
                current += line
                continue
            if current is not None:
                yield page_index, current
            current = None
        if current is not None:
            yield page_index, current


def split_social(token: str) -> tuple[str, str]:
    for social in SOCIAL:
        if token.startswith(social):
            return social, token[len(social):]
    return "OPEN", token


def candidate_profile(text: str) -> dict[str, Any]:
    """Candidate's own category column, e.g. 'OBC HA', 'SEBCD1', 'SC  D1PWD', 'OBC PWD HA'."""
    compact = re.sub(r"\s+", "", text.upper())
    social, rest = split_social(compact)
    flags = []
    for flag in CANDIDATE_FLAGS:
        if flag in rest:
            flags.append(flag)
            rest = rest.replace(flag, "", 1)
    if social == "SOBC":
        social = "OBC"  # SOBC (special backward class) competes for OBC seats
    return {"social": social, "flags": flags}


def seat_category(quota_text: str) -> tuple[str, bool] | None:
    """Map the allotted seat's quota text to (category, women_seat). None when not a seat."""
    text = clean(quota_text).upper()
    if not text or any(marker.upper() in text for marker in NOT_ALLOTTED_MARKERS):
        return None
    tokens = text.replace("(EMD)", "").replace("(EMR)", "").split()
    head = tokens[0]
    women = "(W)" in text or "W" in tokens or any(WOMEN_TOKEN_RE.fullmatch(token) for token in tokens)

    if head == "AIQ":
        return "AIQ", False
    if head == "NRI":
        return "NRI", False
    if head == "I.Q.":
        return "IQ", False
    if head.startswith("PWD-") or head == "PEM":
        social = head[4:] if head.startswith("PWD-") else (tokens[1] if len(tokens) > 1 else "OPEN")
        social = PWD_ALIASES.get(social, social)
        return f"PWD-{social if social in SEAT_SOCIAL else 'OPEN'}", False
    if head.startswith("ORPHANC"):
        return "ORP-C", False
    if head.startswith("ORPHAN"):
        return "ORP-A", False
    if head.startswith("DEF") and head[3:4] in {"1", "2", "3"}:
        return f"DEF{head[3]}", women
    if head == "MKB":
        return "MKB", women
    if "MINO" in tokens:
        return "MINORITY", women

    base = head.split("(")[0]
    if base == "HEM" and len(tokens) > 1:
        social = tokens[1].rstrip("W") if tokens[1] not in SEAT_SOCIAL else tokens[1]
        return f"HA-{social}", women
    if base.startswith("EM"):
        base = base[2:]
    elif base.startswith("H") and base not in SEAT_SOCIAL:
        social = base[1:]
        if social not in SEAT_SOCIAL and social.endswith("W"):
            social = social[:-1]
        return (f"HA-{social}" if social in SEAT_SOCIAL else "HA-OPEN"), women
    if base not in SEAT_SOCIAL and base.endswith("W") and base[:-1] in SEAT_SOCIAL:
        base = base[:-1]
    if base in SEAT_SOCIAL:
        return base, women
    return None


def seat_quota_label(category: str, women: bool) -> str:
    return f"{category} (W)" if women else category


def parse_row_line(line: str) -> dict[str, Any] | None:
    start = ROW_START_RE.match(line)
    if not start:
        return None
    name_start = len(start.group("prefix"))
    gender_at = name_start + NAME_WIDTH
    gender = line[gender_at:gender_at + 1]
    if gender not in {"M", "F"}:
        return None
    cat_start = gender_at + 1
    cat_end = cat_start + CATEGORY_WIDTH
    # The candidate category text sometimes overflows into the quota column ("SC  HAORP-" + "C ...").
    while cat_end < len(line) and line[cat_end - 1] != " " and line[cat_end] != " ":
        cat_end += 1
    rest = line[cat_end:]
    college = COLLEGE_RE.search(rest)
    if not college:
        return {"allotted": False, "air": int(start.group("air"))}
    quota_text = rest[: college.start()]
    seat = seat_category(quota_text)
    if seat is None:
        return {"allotted": False, "air": int(start.group("air"))}
    college_name = college.group("name").rstrip()
    carry = CARRY_OVER_RE.search(college_name)
    status = clean(carry.group("status")) if carry else None
    if carry:
        college_name = college_name[: carry.start()]
    category, women = seat
    return {
        "allotted": True,
        "air": int(start.group("air")),
        "gender": "Female" if gender == "F" else "Male",
        "candidate": candidate_profile(line[cat_start:cat_end]),
        "quotaText": clean(quota_text),
        "category": category,
        "women": women,
        "collegeCode": college.group("code"),
        "collegeName": clean(college_name),
        "carryOverStatus": status,
    }


def parse_maharashtra_cap_pdf(
    pdf_path: Path,
    *,
    year: int,
    round_name: str,
    source_url: str,
    include_carry_over: bool = False,
) -> dict[str, Any]:
    """Parse a CET Cell 'Provisional Selection List' (MBBS/BDS) into per-seat-category cutoff groups.

    `category` is the category of the allotted SEAT (OPEN, OBC, ..., PWD-OPEN, HA-OBC, DEF1, IQ,
    MINORITY, AIQ, NRI, ORP-A/C, MKB), not the candidate's own category: an OBC candidate on an
    OPEN seat counts towards OPEN. PwD, hilly-area, defence, institute-quota and minority seats are
    separate categories so they never inflate the OPEN closing rank. Women-reserved seats keep the
    same category with quota "<category> (W)".

    Rows from round 2 onwards marked (Ret.)/(No Pref)/(No Change) hold an earlier round's seat and
    are not counted again unless include_carry_over is set.
    """
    content_hash = sha256(pdf_path)
    reader = PdfReader(str(pdf_path))
    source_file = source_file_label(pdf_path)
    rows: list[dict[str, Any]] = []
    stats: Counter[str] = Counter()

    for page_index, line in iter_row_lines(reader):
        parsed = parse_row_line(line)
        if parsed is None:
            stats["unparsed"] += 1
            continue
        stats["candidates"] += 1
        if not parsed["allotted"]:
            stats["notAllotted"] += 1
            continue
        if parsed["carryOverStatus"] and not include_carry_over:
            stats["carryOver"] += 1
            continue
        stats["counted"] += 1
        parsed["page"] = page_index
        rows.append(parsed)

    # One canonical name per college code (wrapped rows can garble an individual name).
    names_by_code: dict[str, Counter[str]] = defaultdict(Counter)
    for row in rows:
        names_by_code[row["collegeCode"]][row["collegeName"]] += 1
    canonical = {code: names.most_common(1)[0][0] for code, names in names_by_code.items()}

    groups: dict[tuple[str, ...], dict[str, Any]] = {}
    page_sets: dict[tuple[str, ...], set[int]] = defaultdict(set)
    for row in rows:
        code = row["collegeCode"]
        college_name = canonical[code]
        course = infer_course(college_name, code)
        quota = seat_quota_label(row["category"], row["women"])
        counselling_type = "Private university AIQ (state CAP)" if row["category"] == "AIQ" else "State quota"
        key = (str(year), AUTHORITY, "Maharashtra", counselling_type, round_name, quota, code, course, row["category"])
        rank = row["air"]
        page_sets[key].add(row["page"])
        existing = groups.get(key)
        if existing:
            existing["openingRank"] = min(existing["openingRank"], rank)
            existing["closingRank"] = max(existing["closingRank"], rank)
            existing["allottedRows"] += 1
            continue
        groups[key] = {
            "exam": "NEET-UG",
            "year": year,
            "authority": AUTHORITY,
            "state": "Maharashtra",
            "counsellingType": counselling_type,
            "round": round_name,
            "quota": quota,
            "collegeCode": code,
            "collegeName": college_name,
            "course": course,
            "category": row["category"],
            "openingRank": rank,
            "closingRank": rank,
            "allottedRows": 1,
            "sourceUrl": source_url,
            "sourceFile": source_file,
            "sourcePages": [],
            "contentHash": content_hash,
            "parserVersion": PARSER_VERSION,
            "verificationStatus": "parsed_from_official_state_pdf",
        }

    cutoffs = []
    for key, record in groups.items():
        record["sourcePages"] = sorted(page_sets[key])
        cutoffs.append(record)
    cutoffs.sort(key=sort_key)
    return {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "parserVersion": PARSER_VERSION,
        "rawRows": len(rows),
        "cutoffGroups": len(cutoffs),
        "cutoffs": cutoffs,
        "parseStats": dict(stats),
    }


def sort_key(item: dict[str, Any]) -> tuple[Any, ...]:
    return (
        str(item.get("state", "")),
        item.get("year") or 0,
        str(item.get("round", "")),
        str(item.get("collegeName", "")),
        str(item.get("category", "")),
        item.get("closingRank") or 0,
    )


def merge_into_existing(existing: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """Keep every existing cutoff group except the (state, year, round) slices being re-imported."""
    replaced = {(str(row.get("state", "")).lower(), row.get("year"), str(row.get("round"))) for row in new["cutoffs"]}
    kept = [
        row
        for row in existing.get("cutoffs", [])
        if (str(row.get("state", "")).lower(), row.get("year"), str(row.get("round"))) not in replaced
    ]
    kept_raw = sum(int(row.get("allottedRows") or 0) for row in kept)
    cutoffs = kept + new["cutoffs"]
    cutoffs.sort(key=sort_key)
    return {
        "generatedAt": new["generatedAt"],
        "parserVersion": new["parserVersion"],
        "rawRows": kept_raw + new["rawRows"],
        "cutoffGroups": len(cutoffs),
        "cutoffs": cutoffs,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Import official state NEET UG cutoff/allotment PDFs.")
    parser.add_argument("--state", required=True, choices=["maharashtra"])
    parser.add_argument("--pdf", required=True)
    parser.add_argument("--year", required=True, type=int)
    parser.add_argument("--round", required=True, dest="round_name")
    parser.add_argument("--source-url", required=True)
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument(
        "--merge",
        action="store_true",
        help="Merge into the existing --out file: replace only this state+year+round, keep everything else.",
    )
    parser.add_argument(
        "--include-carry-over",
        action="store_true",
        help="Also count R2+ rows that hold an earlier round's seat ((Ret.)/(No Pref)/(No Change)).",
    )
    args = parser.parse_args()

    pdf_path = Path(args.pdf).resolve()
    if not pdf_path.exists():
        raise SystemExit(f"PDF not found: {pdf_path}")

    payload = parse_maharashtra_cap_pdf(
        pdf_path,
        year=args.year,
        round_name=args.round_name,
        source_url=args.source_url,
        include_carry_over=args.include_carry_over,
    )
    stats = payload.pop("parseStats")
    imported = {"rawRows": payload["rawRows"], "cutoffGroups": payload["cutoffGroups"], **stats}
    if payload["cutoffGroups"] == 0:
        raise SystemExit(f"No allotment rows parsed from {pdf_path}; refusing to write. Stats: {stats}")

    out_path = Path(args.out).resolve()
    if args.merge and out_path.exists():
        existing = json.loads(out_path.read_text(encoding="utf-8"))
        payload = merge_into_existing(existing, payload)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"out": str(out_path), "imported": imported, "rawRows": payload["rawRows"], "cutoffGroups": payload["cutoffGroups"]}, indent=2))


if __name__ == "__main__":
    main()
