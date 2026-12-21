"""Website pop-up enquiries with recorded consent (contract: docs/mba-api.md -> "Website pop-ups").

``POST /public/enquiries`` (anonymous) saves ``mbaEnquiries/{id}`` = ``{ name, phone, email, popupId, collegeSlugs,
percentile, page, utm, configVersion, consent{given, text, version, at, ipHash, userAgent}, status: "new", day,
createdAt, leadSent, leadSentAt }`` and then hands the lead to the callers' CRM (``lead_capture.send_to_leads``, source
``mba_popup``, best effort). The consent text and version must be the ones the pop-up config currently shows, so the
saved proof is exactly what the visitor agreed to. ``ipHash`` = salted SHA-256 (``MBA_IP_HASH_SALT``); the raw IP is
never stored or logged, nor is the request body.

``GET /admin/enquiries`` (capability ``growth``) lists them for follow-up. Never exposed publicly.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from api.auth import CurrentAdmin
from api.db import SafeFirestore, get_db
from api.db.firebase import DB_TIMEOUT

from . import lead_capture
from .admin_roles import growth_admin
from .rate_limit import TokenBucket, client_ip, ip_hash
from .site_popups import (MAX_COLLEGES, NO_STORE, POPUP_LABEL, PopupId, clean_page, clean_slugs, increment_stats,
                          load_popup, parse_range)
from .store import iso, local_date, query_eq, utcnow

log = logging.getLogger(__name__)
router = APIRouter()

ENQUIRIES = "mbaEnquiries"
PHONE_RE = re.compile(r"^[6-9]\d{9}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
UTM_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,29}$")
MAX_UTM = 5
MAX_UTM_VALUE = 100
USER_AGENT_LIMIT = 200

ENQUIRY_IP_BUCKET = TokenBucket(capacity=5, refill_per_second=1 / 120)  # per IP: 5 at once, then one every 2 min
ENQUIRY_PHONE_BUCKET = TokenBucket(capacity=3, refill_per_second=1 / 600)  # per phone: 3, then one every 10 min


def normalize_phone(raw: str) -> str:
    """Indian mobile as 10 digits; spaces/dashes and a +91 prefix are accepted."""
    phone = re.sub(r"[\s-]", "", raw)
    if phone.startswith("+91"):
        phone = phone[3:]
    if not PHONE_RE.match(phone):
        raise ValueError("phone must be a 10-digit Indian mobile number starting with 6-9")
    return phone


def _squash(text: str) -> str:
    return " ".join(text.split())


class EnquiryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=80)
    phone: str = Field(min_length=10, max_length=20)
    email: str | None = Field(default=None, max_length=120)
    popupId: PopupId
    collegeSlugs: list[str] = Field(default_factory=list, max_length=MAX_COLLEGES)
    percentile: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    page: str = Field(min_length=1, max_length=200)
    utm: dict[str, str] | None = None
    consentGiven: bool
    consentText: str = Field(min_length=1, max_length=400)
    consentVersion: str = Field(min_length=1, max_length=20)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return _squash(value)

    @field_validator("phone")
    @classmethod
    def _phone(cls, value: str) -> str:
        return normalize_phone(value)

    @field_validator("email")
    @classmethod
    def _email(cls, value: str | None) -> str | None:
        if not value:
            return None
        if not EMAIL_RE.match(value):
            raise ValueError("email is not valid")
        return value.lower()

    @field_validator("collegeSlugs")
    @classmethod
    def _slugs(cls, value: list[str]) -> list[str]:
        return clean_slugs(value)

    @field_validator("percentile")
    @classmethod
    def _two_dp(cls, value: float | None) -> float | None:
        return None if value is None else round(value, 2)

    @field_validator("page")
    @classmethod
    def _page(cls, value: str) -> str:
        return clean_page(value)

    @field_validator("utm")
    @classmethod
    def _utm(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if not value:
            return None
        if len(value) > MAX_UTM:
            raise ValueError(f"utm can have at most {MAX_UTM} keys")
        out = {}
        for key, text in value.items():
            if not UTM_KEY_RE.match(key) or len(text) > MAX_UTM_VALUE:
                raise ValueError(f"utm keys are short lowercase names and values at most {MAX_UTM_VALUE} characters")
            out[key] = text.strip()
        return out

    @field_validator("consentGiven")
    @classmethod
    def _consent(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("consent is required to send an enquiry")
        return value


class EnquiryReceipt(BaseModel):
    id: str
    status: str  # "received"


class Consent(BaseModel):
    given: bool
    text: str
    version: str
    at: str
    ipHash: str | None
    userAgent: str | None


class AdminEnquiry(BaseModel):
    id: str
    name: str
    phone: str
    email: str | None
    popupId: str
    collegeSlugs: list[str]
    percentile: float | None
    page: str | None
    utm: dict[str, str] | None
    configVersion: int | None
    consent: Consent | None
    status: str
    leadSent: bool | None
    createdAt: str


class AdminEnquiriesResponse(BaseModel):
    from_: str = Field(alias="from")
    to: str
    enquiries: list[AdminEnquiry]  # newest first
    truncated: bool  # more enquiries in the range than ``limit``

    model_config = ConfigDict(populate_by_name=True)


@router.post("/public/enquiries", response_model=EnquiryReceipt)
def create_enquiry(body: EnquiryInput, request: Request, response: Response,
                   db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    response.headers["Cache-Control"] = NO_STORE
    ip = client_ip(request)
    ENQUIRY_IP_BUCKET.check(ip, "Too many enquiries from this network. Please try again in a few minutes.")
    popup = load_popup(db, body.popupId)
    if _squash(body.consentText) != _squash(popup["consentText"]) or body.consentVersion != popup["consentVersion"]:
        raise HTTPException(422, "The consent text has changed. Please reload the page and try again.")
    ENQUIRY_PHONE_BUCKET.check(body.phone, "We already have your enquiry. A counsellor will call you soon.")

    now = utcnow()
    doc_id = uuid.uuid4().hex
    data = {
        "name": body.name, "phone": body.phone, "email": body.email, "popupId": body.popupId,
        "collegeSlugs": body.collegeSlugs, "percentile": body.percentile, "page": body.page, "utm": body.utm,
        "configVersion": popup["version"],
        "consent": {"given": True, "text": popup["consentText"], "version": popup["consentVersion"], "at": iso(now),
                    "ipHash": ip_hash(ip), "userAgent": (request.headers.get("user-agent") or "")[:USER_AGENT_LIMIT] or None},
        "status": "new", "day": local_date(now).isoformat(), "createdAt": iso(now), "leadSent": None, "leadSentAt": None,
    }
    ref = db.collection(ENQUIRIES).document(doc_id)
    ref.create(data, timeout=DB_TIMEOUT)

    # Callers' Leads list (best effort: the enquiry is saved whatever the CRM does).
    try:
        sent = lead_capture.send_to_leads(lead_capture.popup_lead_payload(
            phone=body.phone, name=body.name, email=body.email, popup_label=POPUP_LABEL[body.popupId],
            colleges=body.collegeSlugs, percentile=body.percentile, page=body.page))
    except Exception as exc:
        log.warning("Pop-up enquiry could not be sent to Leads: %s", type(exc).__name__)
        sent = False
    try:
        ref.update({"leadSent": bool(sent), "leadSentAt": iso(utcnow()) if sent else None}, timeout=DB_TIMEOUT)
        increment_stats(db, body.popupId, data["day"], {"submit": 1},
                        {slug: {"submit": 1} for slug in body.collegeSlugs}, {str(popup["version"]): {"submit": 1}})
    except Exception as exc:
        log.warning("Pop-up enquiry follow-up writes failed: %s", type(exc).__name__)
    return {"id": doc_id, "status": "received"}


def _admin_row(doc_id: str, d: dict[str, Any]) -> dict[str, Any]:
    consent = d.get("consent") if isinstance(d.get("consent"), dict) else None
    return {
        "id": doc_id, "name": d.get("name") or "", "phone": d.get("phone") or "", "email": d.get("email"),
        "popupId": d.get("popupId") or "", "collegeSlugs": d.get("collegeSlugs") or [], "percentile": d.get("percentile"),
        "page": d.get("page"), "utm": d.get("utm"), "configVersion": d.get("configVersion"),
        "consent": {"given": bool(consent.get("given")), "text": consent.get("text") or "",
                    "version": consent.get("version") or "", "at": consent.get("at") or "",
                    "ipHash": consent.get("ipHash"), "userAgent": consent.get("userAgent")} if consent else None,
        "status": d.get("status") or "new", "leadSent": d.get("leadSent"), "createdAt": d.get("createdAt") or "",
    }


@router.get("/admin/enquiries", response_model=AdminEnquiriesResponse, response_model_by_alias=True)
def admin_enquiries(
    response: Response,
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = None,
    popupId: PopupId | None = None,  # noqa: N803 - query name in the contract
    limit: int = Query(default=100, ge=1, le=500),
    _admin: CurrentAdmin = Depends(growth_admin),
    db: SafeFirestore = Depends(get_db),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = NO_STORE
    frm, end = parse_range(from_, to, default_days=7)
    rows: list[dict[str, Any]] = []
    truncated = False
    day = end
    while day >= frm:  # one equality query per India-time day, newest first (no composite index needed)
        found = [_admin_row(doc_id, d) for doc_id, d in query_eq(db, ENQUIRIES, "day", day.isoformat())
                 if not popupId or d.get("popupId") == popupId]
        found.sort(key=lambda r: r["createdAt"], reverse=True)
        rows.extend(found)
        if len(rows) > limit:
            truncated = True
            break
        day -= timedelta(days=1)
    return {"from": frm.isoformat(), "to": end.isoformat(), "enquiries": rows[:limit], "truncated": truncated}
