"""Website visitor sources (was college-search-api + Neon ``referrer_logs``).

``siteVisits/{id}``          one document per visit, kept as the full record and for "recent visits".
``siteVisitHours/{hour}-{n}`` totals per UTC hour and distinct (source, referrer, page, utm) combination, spread
                             over ``SHARDS`` documents by combination so one hour never reaches Firestore's 1 MiB limit.

The dashboard reads the hourly documents (at most 720 for 30 days) instead of every visit. History imported
from Neon lives in its own ``{hour}-neon`` documents, so the import can be re-run without double counting.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from google.cloud.firestore_v1.base_query import FieldFilter
from google.cloud.firestore_v1.transforms import Increment
from pydantic import BaseModel, Field

from api.auth import require_admin_roles
from api.db import SafeFirestore, get_db
from api.db.firebase import DB_TIMEOUT
from api.mba.rate_limit import TokenBucket, client_ip

VISITS = "siteVisits"
HOURS = "siteVisitHours"
HOUR_MS = 3_600_000
QUERY_TIMEOUT = 25
FIELDS = ("source", "referrerUrl", "landingPage", "utmSource", "utmMedium", "utmCampaign")
LIMITS = dict(zip(FIELDS, (64, 512, 256, 128, 128, 128)))
DEFAULTS = {"source": "direct", "landingPage": "/"}
# The values the website sends (Website src/App.tsx useVisitorTracking); anything else counts as a referral.
SOURCES = frozenset({"direct", "google", "bing", "yahoo", "facebook", "instagram", "twitter/x", "linkedin",
                     "youtube", "whatsapp", "quora", "reddit", "telegram", "referral"})
SHARDS = 16

router = APIRouter(prefix="/api/v1/visits", tags=["Visits"])
# Same roles as the Admin panel's /referrers page (Admin src/lib/rbac.ts).
visits_admin = require_admin_roles(lambda: frozenset({"superAdmin", "marketing"}))
TRACK_BUCKET = TokenBucket(capacity=20, refill_per_second=0.2)


class Visit(BaseModel):
    # Generous caps that only reject junk bodies; clean() cuts every field to LIMITS for storage.
    source: str = Field(default="direct", max_length=200)
    referrerUrl: str = Field(default="", max_length=4096)
    landingPage: str = Field(default="/", max_length=2048)
    utmSource: str = Field(default="", max_length=1024)
    utmMedium: str = Field(default="", max_length=1024)
    utmCampaign: str = Field(default="", max_length=1024)


def safe_url(value: str) -> str:
    """Only http(s) links reach the admin page (it renders them as <a href>), never javascript: or data:."""
    return value if value.lower().startswith(("https://", "http://")) else ""


def clean(values: dict[str, Any]) -> dict[str, str]:
    out = {f: str(values.get(f) or DEFAULTS.get(f, ""))[: LIMITS[f]] for f in FIELDS}
    source = out["source"].strip().lower()
    out["source"] = source if source in SOURCES else "referral"
    out["referrerUrl"] = safe_url(out["referrerUrl"])
    if not out["landingPage"].startswith("/"):
        out["landingPage"] = "/"
    return out


def hour_of(created_at: int) -> int:
    return created_at - created_at % HOUR_MS


def hour_id(hour: int) -> str:
    return datetime.fromtimestamp(hour / 1000, timezone.utc).strftime("%Y%m%d%H")


def shard_of(key: str) -> int:
    return int(key[1:], 16) % SHARDS


def combo_key(visit: dict[str, str]) -> tuple[str, str]:
    """(map key, readable value) of a visit's combination. The hash keeps URLs out of field names."""
    text = json.dumps([visit[f] for f in FIELDS], ensure_ascii=False, separators=(",", ":"))
    return "c" + hashlib.sha1(text.encode()).hexdigest()[:16], text


def record_visit(db: SafeFirestore, visit: dict[str, str], created_at: int) -> None:
    raw = {**visit, "createdAt": created_at}
    raw_ref = db.collection(VISITS).document()
    hour = hour_of(created_at)
    key, text = combo_key(visit)
    batch = db.batch()
    batch.set(raw_ref, raw)
    batch.set(db.collection(HOURS).document(f"{hour_id(hour)}-{shard_of(key)}"),
              {"hour": hour, "total": Increment(1), "combos": {key: {"k": text, "n": Increment(1)}}}, merge=True)
    try:
        batch.commit(timeout=DB_TIMEOUT)
    except Exception as error:  # e.g. a full or busy hour document: keep the visit itself
        print(f"visits/track: hour totals not updated: {type(error).__name__}: {error}")
        try:
            raw_ref.set(raw, timeout=DB_TIMEOUT)
        except Exception as raw_error:  # tracking must never fail the page
            print(f"visits/track: visit not saved: {type(raw_error).__name__}: {raw_error}")


@router.post("/track", summary="Record one website visit")
def track(visit: Visit, request: Request, db: SafeFirestore = Depends(get_db)) -> dict[str, bool]:
    TRACK_BUCKET.check(client_ip(request))
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    record_visit(db, clean(visit.model_dump()), now)
    return {"ok": True}


def _share(count: int, total: int) -> float:
    return round(count / total * 100, 1) if total else 0


def summarise(hours: Iterable[dict[str, Any]]) -> dict[str, Any]:
    sources: Counter[str] = Counter()
    pages: dict[str, Counter[str]] = defaultdict(Counter)
    urls: Counter[tuple[str, str]] = Counter()
    campaigns: Counter[tuple[str, str, str]] = Counter()
    for doc in hours:
        for combo in (doc.get("combos") or {}).values():
            source, url, page, utm_source, utm_medium, utm_campaign = json.loads(combo["k"])
            count = combo["n"]
            sources[source] += count
            pages[page][source] += count
            if safe_url(url):
                urls[url, source] += count
            if utm_campaign:
                campaigns[utm_campaign, utm_source, utm_medium] += count
    total = sum(sources.values())
    top_pages = sorted(pages.items(), key=lambda p: (-p[1].total(), p[0]))[:100]
    return {
        "total": total,
        "sources": [{"source": s, "count": n, "percentage": _share(n, total)} for s, n in sources.most_common()],
        "landingPages": [{"page": p, "count": c.total(), "percentage": _share(c.total(), total),
                          "topSource": c.most_common(1)[0][0]} for p, c in top_pages],
        "referrerUrls": [{"url": u, "source": s, "count": n, "percentage": _share(n, total)}
                         for (u, s), n in urls.most_common(30)],
        "utmCampaigns": [{"campaign": c, "source": s, "medium": m, "count": n, "percentage": _share(n, total)}
                         for (c, s, m), n in campaigns.most_common(30)],
    }


PERIOD_HOURS = {"24h": 24, "7d": 7 * 24, "30d": 30 * 24}


@router.get("/referrers", summary="Where visitors came from (admin)", dependencies=[Depends(visits_admin)])
def referrers(
    response: Response,
    period: Literal["24h", "7d", "30d"] = "24h",
    date: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="One UTC day"),
    db: SafeFirestore = Depends(get_db),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    if date:
        try:
            day = datetime.fromisoformat(date).replace(tzinfo=timezone.utc)
        except ValueError as error:
            raise HTTPException(400, "Invalid date.") from error
        start, end = int(day.timestamp() * 1000), int((day + timedelta(days=1)).timestamp() * 1000)
    else:
        # The current hour and the full hours before it.
        end = hour_of(int(datetime.now(timezone.utc).timestamp() * 1000)) + HOUR_MS
        start = end - PERIOD_HOURS[period] * HOUR_MS

    def between(collection: str, field: str) -> Any:
        return (db.collection(collection).where(filter=FieldFilter(field, ">=", start))
                .where(filter=FieldFilter(field, "<", end)))

    hours = [snap.to_dict() or {} for snap in between(HOURS, "hour").stream(timeout=QUERY_TIMEOUT)]
    recent = [snap.to_dict() or {} for snap in between(VISITS, "createdAt")
              .order_by("createdAt", direction="DESCENDING").limit(40).stream(timeout=QUERY_TIMEOUT)]
    return {
        "period": f"day:{date}" if date else period,
        **summarise(hours),
        "recent": [{**{f: row.get(f, "") for f in FIELDS}, "referrerUrl": safe_url(str(row.get("referrerUrl") or "")),
                    "timestamp": row["createdAt"]} for row in recent],
    }
