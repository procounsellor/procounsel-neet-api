"""Website pop-ups for CAT College Predictor 2.0: admin config, change log, anonymous counters (docs/mba-api.md).

Two pop-ups, ids ``partnerFeatured`` and ``lowCatGuidance``:

* ``mbaSiteConfig/{popupId}`` = ``{ popupId, enabled, thresholdPercentile, collegeSlugs, frequency{cooldownHours,
  maxPerSession, maxPerDays}, startDelayMs, title, body, ctaLabel, consentText, consentVersion, version, updatedAt,
  updatedBy }``. No doc = the built-in default with ``enabled: false`` and ``version: 0``.
* ``mbaSiteConfigHistory/{autoId}`` = ``{ popupId, version, before, after, changedFields, changedBy, role, changedAt }``,
  written in the same batch as the config (atomic), so every published change is on record.
* ``mbaPopupStats/{popupId}_{YYYY-MM-DD}`` (India-time day) = ``{ popupId, day, counts.<type>, byCollege.<slug>.<type>,
  byVersion.<configVersion>.<type>, updatedAt }``, server-side increments only. No personal data, no page, no IP.

Copy rules: title/body/ctaLabel/consentText may not contain the banned phrases below (no admission promises);
"Get Direct Admission Guidance" is the owner's chosen CTA and is allowed.
"""

from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from google.api_core import exceptions as gexc
from google.cloud.firestore_v1.client import Client as _FirestoreClient
from google.cloud.firestore_v1.transforms import Increment
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator

from api.auth import CurrentAdmin
from api.db import SafeFirestore, get_db
from api.db.firebase import DB_TIMEOUT

from .admin_roles import growth_admin, growth_reader
from .rate_limit import TokenBucket, client_ip
from .store import as_dict, iso, local_date, query_eq, stream_all, utcnow

log = logging.getLogger(__name__)
router = APIRouter()

CONFIG = "mbaSiteConfig"
HISTORY = "mbaSiteConfigHistory"
STATS = "mbaPopupStats"

PopupId = Literal["partnerFeatured", "lowCatGuidance"]
POPUP_IDS: tuple[str, ...] = ("partnerFeatured", "lowCatGuidance")
POPUP_LABEL = {"partnerFeatured": "Featured partner colleges", "lowCatGuidance": "Low CAT percentile guidance"}
EventType = Literal["impression", "click", "dismiss", "submit", "suppressed"]
EVENT_TYPES: tuple[str, ...] = ("impression", "click", "dismiss", "submit", "suppressed")

PUBLIC_CACHE = "public, max-age=300, s-maxage=300, stale-while-revalidate=60"
NO_STORE = "private, no-store"
KEBAB_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
MAX_SLUG = 80
MAX_COLLEGES = 10
MAX_EVENTS = 20
MAX_EVENTS_BYTES = 16_384
MAX_RANGE_DAYS = 92
CONFIG_FIELDS = ("enabled", "thresholdPercentile", "collegeSlugs", "frequency", "startDelayMs", "title", "body",
                 "ctaLabel", "consentText", "consentVersion")

# Case-insensitive, whole words (a trailing "s" allowed), any whitespace between words.
BANNED_PHRASES = ("guarantee", "guaranteed", "assured", "confirm seat", "confirmed seat", "management quota", "bypass",
                  "backdoor", "100%", "without merit", "without cat", "donation")
_BANNED_RE = [
    (phrase, re.compile(r"(?<![a-z0-9])" + r"\s+".join(re.escape(w) for w in phrase.split())
                        .replace(r"100%", r"100\s*%") + (r"s?(?![a-z0-9])" if phrase[-1].isalpha() else ""),
                        re.IGNORECASE))
    for phrase in BANNED_PHRASES
]

CONSENT_TEXT = ("I agree that ProCounsel may call, SMS or WhatsApp me about MBA admissions guidance. "
                "My details are used only for this enquiry.")
DEFAULT_FREQUENCY = {"cooldownHours": 24, "maxPerSession": 1, "maxPerDays": 3}
DEFAULTS: dict[str, dict[str, Any]] = {
    "partnerFeatured": {
        "enabled": False, "thresholdPercentile": None, "collegeSlugs": ["sp-jain-dubai", "siu-dubai"],
        "frequency": DEFAULT_FREQUENCY, "startDelayMs": 8000,
        "title": "Explore partner B-schools",
        "body": "These colleges run their own admission process. A ProCounsel counsellor can explain eligibility, "
                "fees and deadlines so you can decide.",
        "ctaLabel": "Get Direct Admission Guidance", "consentText": CONSENT_TEXT, "consentVersion": "v1",
    },
    "lowCatGuidance": {
        "enabled": False, "thresholdPercentile": 80.0, "collegeSlugs": [],
        "frequency": DEFAULT_FREQUENCY, "startDelayMs": 3000,
        "title": "Percentile lower than you hoped?",
        "body": "Many good B-schools accept other exams or their own process. Talk to a ProCounsel counsellor about "
                "options that fit your profile.",
        "ctaLabel": "Get Direct Admission Guidance", "consentText": CONSENT_TEXT, "consentVersion": "v1",
    },
}


def banned_phrase(text: str | None) -> str | None:
    if not text:
        return None
    for phrase, pattern in _BANNED_RE:
        if pattern.search(text):
            return phrase
    return None


def clean_page(value: str) -> str:
    """A site path like ``/mba/cat-college-predictor`` (query and fragment dropped: they can carry personal data)."""
    path = value.strip().split("?", 1)[0].split("#", 1)[0]
    if not path.startswith("/") or path.startswith("//") or any(c.isspace() for c in path):
        raise ValueError("page must be a site path starting with /")
    return path


def clean_slugs(values: list[str]) -> list[str]:
    out: list[str] = []
    for value in values:
        slug = value.strip()
        if len(slug) > MAX_SLUG or not KEBAB_RE.match(slug):
            raise ValueError(f"college slug '{slug[:MAX_SLUG]}' must be kebab-case (a-z, 0-9, -)")
        if slug in out:
            raise ValueError(f"college slug '{slug}' is listed twice")
        out.append(slug)
    return out


# ---------------------------------------------------------------- models
class Frequency(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cooldownHours: int = Field(ge=0, le=720)  # hours before the same pop-up shows again
    maxPerSession: int = Field(ge=0, le=5)
    maxPerDays: int = Field(ge=0, le=30)


class PopupConfigInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    enabled: bool
    # lowCatGuidance shows when the student's overall percentile is strictly below this; ignored for partnerFeatured
    thresholdPercentile: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    collegeSlugs: list[str] | None = Field(default=None, max_length=MAX_COLLEGES)  # order = priority; None = default
    frequency: Frequency
    startDelayMs: int = Field(ge=0, le=60_000)
    title: str = Field(min_length=1, max_length=80)
    body: str = Field(min_length=1, max_length=400)
    ctaLabel: str = Field(min_length=1, max_length=40)
    consentText: str = Field(min_length=1, max_length=400)
    consentVersion: str = Field(min_length=1, max_length=20, pattern=r"^[A-Za-z0-9._-]+$")

    @field_validator("thresholdPercentile")
    @classmethod
    def _two_dp(cls, value: float | None) -> float | None:
        return None if value is None else round(value, 2)

    @field_validator("collegeSlugs")
    @classmethod
    def _slugs(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else clean_slugs(value)

    @field_validator("title", "body", "ctaLabel", "consentText")
    @classmethod
    def _no_promises(cls, value: str) -> str:
        phrase = banned_phrase(value)
        if phrase:
            raise ValueError(f"contains the banned phrase '{phrase}' (no admission promises)")
        return value


class PopupConfig(BaseModel):
    id: PopupId
    enabled: bool
    thresholdPercentile: float | None
    collegeSlugs: list[str]
    frequency: Frequency
    startDelayMs: int
    title: str
    body: str
    ctaLabel: str
    consentText: str
    consentVersion: str
    version: int  # 0 = never configured (built-in default)


class PopupsResponse(BaseModel):
    version: int  # sum of the pop-up versions: changes whenever either pop-up changes
    popups: dict[str, PopupConfig]


class AdminPopupConfig(PopupConfig):
    updatedAt: str | None
    updatedBy: str | None


class AdminPopupsResponse(BaseModel):
    version: int
    popups: dict[str, AdminPopupConfig]


class HistoryEntry(BaseModel):
    id: str
    popupId: str
    version: int
    before: dict[str, Any] | None
    after: dict[str, Any]
    changedFields: list[str]
    changedBy: str | None
    role: str | None
    changedAt: str


class HistoryResponse(BaseModel):
    entries: list[HistoryEntry]  # newest first


class PopupEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    popupId: PopupId
    configVersion: int = Field(ge=0, le=1_000_000)
    type: EventType
    page: str = Field(min_length=1, max_length=200)
    collegeSlug: str | None = Field(default=None, max_length=MAX_SLUG, pattern=KEBAB_RE.pattern)

    @field_validator("page")
    @classmethod
    def _page(cls, value: str) -> str:
        return clean_page(value)


class PopupEventsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    events: list[dict[str, Any]] = Field(min_length=1)


class AcceptedResponse(BaseModel):
    accepted: int


class StatsDay(BaseModel):
    day: str
    counts: dict[str, int]


class PopupStats(BaseModel):
    totals: dict[str, int]
    byCollege: dict[str, dict[str, int]]
    byVersion: dict[str, dict[str, int]]
    days: list[StatsDay]  # oldest first, only days with any event


class StatsResponse(BaseModel):
    from_: str = Field(alias="from")
    to: str
    popups: dict[str, PopupStats]

    model_config = ConfigDict(populate_by_name=True)


# ---------------------------------------------------------------- config reads
def _shape(popup_id: str, stored: dict[str, Any] | None) -> dict[str, Any]:
    """The pop-up as served: stored fields over the built-in defaults (no doc = default, disabled)."""
    data = {**DEFAULTS[popup_id], **{k: v for k, v in (stored or {}).items() if k in CONFIG_FIELDS and v is not None}}
    if stored is None:
        data["enabled"] = False
    if popup_id == "partnerFeatured":
        data["thresholdPercentile"] = None
    return {"id": popup_id, **{k: data.get(k) for k in CONFIG_FIELDS},
            "frequency": {**DEFAULT_FREQUENCY, **(data.get("frequency") or {})},
            "version": int((stored or {}).get("version") or 0)}


def load_stored(db: SafeFirestore, popup_id: str) -> dict[str, Any] | None:
    return as_dict(db.collection(CONFIG).document(popup_id).get(timeout=DB_TIMEOUT))


def load_popup(db: SafeFirestore, popup_id: str) -> dict[str, Any]:
    return _shape(popup_id, load_stored(db, popup_id))


@router.get("/public/site-config/popups", response_model=PopupsResponse)
def public_popups(response: Response, db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    try:
        popups = {pid: load_popup(db, pid) for pid in POPUP_IDS}
        response.headers["Cache-Control"] = PUBLIC_CACHE
    except Exception as exc:  # never break the page: no pop-ups when the config cannot be read
        log.warning("Pop-up config could not be read: %s", type(exc).__name__)
        popups = {pid: _shape(pid, None) for pid in POPUP_IDS}
        response.headers["Cache-Control"] = NO_STORE
    return {"version": sum(p["version"] for p in popups.values()), "popups": popups}


@router.get("/admin/site-config/popups", response_model=AdminPopupsResponse)
def admin_popups(response: Response, _admin: CurrentAdmin = Depends(growth_admin),
                 db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    response.headers["Cache-Control"] = NO_STORE
    popups = {}
    for pid in POPUP_IDS:
        stored = load_stored(db, pid)
        popups[pid] = {**_shape(pid, stored), "updatedAt": (stored or {}).get("updatedAt"),
                       "updatedBy": (stored or {}).get("updatedBy")}
    return {"version": sum(p["version"] for p in popups.values()), "popups": popups}


# ---------------------------------------------------------------- config write
def _expected_version(if_match: str | None) -> int:
    if if_match is None or not if_match.strip():
        raise HTTPException(428, "Send If-Match: <version> (the pop-up's current version; 0 before the first save).")
    raw = if_match.strip()
    raw = raw[2:] if raw.startswith("W/") else raw
    raw = raw.strip('"')
    if not raw.isdigit():
        raise HTTPException(400, "If-Match must be the pop-up's version number.")
    return int(raw)


@router.put("/admin/site-config/popups/{popup_id}", response_model=AdminPopupConfig)
def put_popup(
    popup_id: PopupId,
    body: PopupConfigInput,
    response: Response,
    if_match: str | None = Header(default=None),
    admin: CurrentAdmin = Depends(growth_admin),
    db: SafeFirestore = Depends(get_db),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = NO_STORE
    expected = _expected_version(if_match)
    fields = body.model_dump()
    if popup_id == "lowCatGuidance" and fields["thresholdPercentile"] is None:
        raise HTTPException(422, "thresholdPercentile is required for lowCatGuidance.")
    if popup_id == "partnerFeatured":
        fields["thresholdPercentile"] = None
    if fields["collegeSlugs"] is None:
        fields["collegeSlugs"] = list(DEFAULTS[popup_id]["collegeSlugs"])

    ref = db.collection(CONFIG).document(popup_id)
    snap = ref.get(timeout=DB_TIMEOUT)
    stored = as_dict(snap)
    current = int((stored or {}).get("version") or 0)
    if expected != current:
        raise HTTPException(409, {"message": "This pop-up was changed by someone else. Reload and try again.",
                                  "currentVersion": current})
    before = {k: stored.get(k) for k in CONFIG_FIELDS} if stored is not None else None
    changed = [k for k in CONFIG_FIELDS if before is None or before.get(k) != fields[k]]
    if not changed:  # same content: nothing to write, no new version
        response.headers["ETag"] = f'"{current}"'
        return {**_shape(popup_id, stored), "updatedAt": stored.get("updatedAt"), "updatedBy": stored.get("updatedBy")}

    now = iso(utcnow())
    version = current + 1
    doc = {"popupId": popup_id, **fields, "version": version, "updatedAt": now, "updatedBy": admin.admin_id}
    entry = {"popupId": popup_id, "version": version, "before": before, "after": fields, "changedFields": changed,
             "changedBy": admin.admin_id, "role": admin.role, "changedAt": now}
    batch = db.batch()
    if stored is None:
        batch.create(ref, doc)
    else:  # precondition: nobody wrote the doc since our read (else the whole batch fails)
        batch.update(ref, doc, option=_FirestoreClient.write_option(last_update_time=snap.update_time))
    batch.set(db.collection(HISTORY).document(), entry)
    try:
        batch.commit(timeout=DB_TIMEOUT)
    except (gexc.FailedPrecondition, gexc.Conflict, gexc.Aborted, gexc.AlreadyExists):
        raise HTTPException(409, {"message": "This pop-up was changed by someone else. Reload and try again.",
                                  "currentVersion": None})
    response.headers["ETag"] = f'"{version}"'
    return {**_shape(popup_id, doc), "updatedAt": now, "updatedBy": admin.admin_id}


@router.get("/admin/site-config/popups/history", response_model=HistoryResponse)
def popup_history(
    response: Response,
    popupId: PopupId | None = None,  # noqa: N803 - query name in the contract
    limit: int = Query(default=20, ge=1, le=100),
    _admin: CurrentAdmin = Depends(growth_admin),
    db: SafeFirestore = Depends(get_db),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = NO_STORE
    rows = query_eq(db, HISTORY, "popupId", popupId) if popupId else stream_all(db, HISTORY)
    rows.sort(key=lambda r: (str(r[1].get("changedAt") or ""), int(r[1].get("version") or 0)), reverse=True)
    entries = [{"id": doc_id, "popupId": d.get("popupId") or "", "version": int(d.get("version") or 0),
                "before": d.get("before"), "after": d.get("after") or {}, "changedFields": d.get("changedFields") or [],
                "changedBy": d.get("changedBy"), "role": d.get("role"), "changedAt": d.get("changedAt") or ""}
               for doc_id, d in rows[:limit]]
    return {"entries": entries}


# ---------------------------------------------------------------- counters
def increment_stats(db: SafeFirestore, popup_id: str, day: str, counts: dict[str, int],
                    by_college: dict[str, dict[str, int]] | None = None,
                    by_version: dict[str, dict[str, int]] | None = None, batch: Any = None) -> None:
    """Add to ``mbaPopupStats/{popupId}_{day}`` with server-side increments (merge creates the doc)."""
    def inc(table: dict[str, int]) -> dict[str, Any]:
        return {t: Increment(n) for t, n in table.items() if n}

    data: dict[str, Any] = {"popupId": popup_id, "day": day, "counts": inc(counts), "updatedAt": iso(utcnow())}
    if by_college:
        data["byCollege"] = {slug: inc(table) for slug, table in by_college.items()}
    if by_version:
        data["byVersion"] = {v: inc(table) for v, table in by_version.items()}
    ref = db.collection(STATS).document(f"{popup_id}_{day}")
    if batch is not None:
        batch.set(ref, data, merge=True)
    else:
        ref.set(data, merge=True, timeout=DB_TIMEOUT)


EVENTS_BUCKET = TokenBucket(capacity=30, refill_per_second=0.5)  # per IP: 30 posts at once, then one every 2 s
_events_adapter = TypeAdapter(list[PopupEvent])


@router.post("/public/popup-events", response_model=AcceptedResponse)
def popup_events(body: PopupEventsInput, request: Request, response: Response,
                 db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    response.headers["Cache-Control"] = NO_STORE
    length = request.headers.get("content-length", "")
    if len(body.events) > MAX_EVENTS or (length.isdigit() and int(length) > MAX_EVENTS_BYTES):
        raise HTTPException(413, f"Send at most {MAX_EVENTS} events per request.")
    EVENTS_BUCKET.check(client_ip(request))
    try:
        events = _events_adapter.validate_python(body.events)
    except ValidationError as exc:
        raise HTTPException(422, jsonable_encoder(exc.errors(include_url=False, include_context=False)))

    day = local_date().isoformat()
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    by_college: dict[str, dict[str, Counter[str]]] = defaultdict(lambda: defaultdict(Counter))
    by_version: dict[str, dict[str, Counter[str]]] = defaultdict(lambda: defaultdict(Counter))
    for event in events:
        counts[event.popupId][event.type] += 1
        by_version[event.popupId][str(event.configVersion)][event.type] += 1
        if event.collegeSlug:
            by_college[event.popupId][event.collegeSlug][event.type] += 1
    batch = db.batch()
    for popup_id, table in counts.items():
        increment_stats(db, popup_id, day, dict(table),
                        {s: dict(t) for s, t in by_college[popup_id].items()},
                        {v: dict(t) for v, t in by_version[popup_id].items()}, batch=batch)
    batch.commit(timeout=DB_TIMEOUT)
    return {"accepted": len(events)}


def parse_range(start: str | None, end: str | None, default_days: int) -> tuple[date, date]:
    """``from``/``to`` (YYYY-MM-DD, India-time days, inclusive); 422 when bad or longer than 92 days."""
    try:
        to = date.fromisoformat(end) if end else local_date()
        frm = date.fromisoformat(start) if start else to - timedelta(days=default_days - 1)
    except ValueError:
        raise HTTPException(422, "from and to must be YYYY-MM-DD.")
    if frm > to:
        raise HTTPException(422, "from must be on or before to.")
    if (to - frm).days + 1 > MAX_RANGE_DAYS:
        raise HTTPException(422, f"The range can be at most {MAX_RANGE_DAYS} days.")
    return frm, to


def _ints(table: Any) -> dict[str, int]:
    return {k: int(v) for k, v in (table or {}).items() if isinstance(v, (int, float))} if isinstance(table, dict) else {}


@router.get("/admin/popup-stats", response_model=StatsResponse, response_model_by_alias=True)
def popup_stats(
    response: Response,
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = None,
    _admin: CurrentAdmin = Depends(growth_reader),
    db: SafeFirestore = Depends(get_db),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = NO_STORE
    frm, end = parse_range(from_, to, default_days=30)
    out: dict[str, Any] = {}
    for pid in POPUP_IDS:
        totals: Counter[str] = Counter({t: 0 for t in EVENT_TYPES})
        colleges: dict[str, Counter[str]] = defaultdict(Counter)
        versions: dict[str, Counter[str]] = defaultdict(Counter)
        days = []
        for _doc_id, data in query_eq(db, STATS, "popupId", pid):
            day = str(data.get("day") or "")
            if not (frm.isoformat() <= day <= end.isoformat()):
                continue
            counts = _ints(data.get("counts"))
            totals.update(counts)
            for slug, table in (data.get("byCollege") or {}).items():
                colleges[slug].update(_ints(table))
            for version, table in (data.get("byVersion") or {}).items():
                versions[version].update(_ints(table))
            days.append({"day": day, "counts": counts})
        days.sort(key=lambda d: d["day"])
        out[pid] = {"totals": dict(totals), "byCollege": {k: dict(v) for k, v in sorted(colleges.items())},
                    "byVersion": {k: dict(v) for k, v in sorted(versions.items(), key=lambda kv: int(kv[0]))
                                  if k.isdigit()}, "days": days}
    return {"from": frm.isoformat(), "to": end.isoformat(), "popups": out}
