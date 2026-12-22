"""Student reviews of MBA colleges, pre-moderated (contract: docs/mba-api.md -> "College reviews and Q&A").

``mbaCollegeReviews/{sha256(userId|slug)[:40]}`` — one review per student per college (the doc id enforces it):
``{ collegeSlug, collegeName, programme, batch, graduationYear, relationship, ratings{overall, placements, faculty,
infrastructure, hostel|null, roi}, title, text, pros, cons, consent{given, text, at}, userId, authorInitials, showInitials,
ipHash, flags[], status, rejectionReason, approvedAt, moderatedBy, moderatedAt, moderationLog[], createdAt,
updatedAt }``.

Public: only ``approved`` reviews, without userId / IP / flags, author = "Verified student" or initials. The
aggregate is computed from approved reviews only; with none it is ``count: 0`` and ``averages: null``. Nothing is
ever seeded: every review is a real student's submission. Shared rules: ``ugc.py``.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from api.auth import CurrentAdmin, CurrentUser
from api.db import SafeFirestore, get_db
from api.db.firebase import DB_TIMEOUT

from . import ugc
from .admin_roles import community_moderator, community_reader
from .community import consume
from .store import get_doc, iso, local_date, query_eq, utcnow

router = APIRouter()

REVIEWS = "mbaCollegeReviews"
NOT_FOUND = "Review not found."
RATING_KEYS = ("overall", "placements", "faculty", "infrastructure", "hostel", "roi")
TEXT_FIELDS = ("programme", "title", "text", "pros", "cons")
TITLE_MIN, TITLE_MAX = 10, 120
TEXT_MIN, TEXT_MAX = 150, 5000
PROS_MAX = 1000
EARLIEST_YEAR = 1980
CONSENT_TEXT = ("I confirm this review is my own honest experience, and I agree that ProCounsel may publish it "
                "after moderation without my name, phone number or e-mail.")

BATCH_RE = re.compile(r"^\d{4}(-\d{2,4})?$")
Relationship = Literal["current_student", "alumnus"]


def review_id(user_id: str, slug: str) -> str:
    return hashlib.sha256(f"{user_id}|{slug}".encode("utf-8")).hexdigest()[:40]


# ---------------------------------------------------------------- models
class Ratings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    overall: int = Field(ge=1, le=5)
    placements: int = Field(ge=1, le=5)
    faculty: int = Field(ge=1, le=5)
    infrastructure: int = Field(ge=1, le=5)
    hostel: int | None = Field(default=None, ge=1, le=5)  # null = no hostel / not used
    roi: int = Field(ge=1, le=5)


class ReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    collegeSlug: str = Field(min_length=2, max_length=80)
    programme: str = Field(min_length=2, max_length=120)
    batch: str | None = Field(default=None, max_length=20)  # e.g. "2024-26"
    graduationYear: int
    relationship: Relationship
    ratings: Ratings
    title: str = Field(min_length=TITLE_MIN, max_length=TITLE_MAX)
    text: str = Field(min_length=TEXT_MIN, max_length=TEXT_MAX)
    pros: str | None = Field(default=None, max_length=PROS_MAX)
    cons: str | None = Field(default=None, max_length=PROS_MAX)
    consentToPublish: bool
    showInitials: bool = False

    @field_validator("consentToPublish")
    @classmethod
    def _consent(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("consent to publish is required")
        return value

    @field_validator("batch")
    @classmethod
    def _batch(cls, value: str | None) -> str | None:
        if value and not BATCH_RE.match(value):
            raise ValueError("batch looks like 2024-26")
        return value or None

    @model_validator(mode="after")
    def _years(self) -> "ReviewInput":
        this_year = local_date().year
        if not EARLIEST_YEAR <= self.graduationYear <= this_year + 3:
            raise ValueError(f"graduationYear must be between {EARLIEST_YEAR} and {this_year + 3}")
        if self.relationship == "alumnus" and self.graduationYear > this_year:
            raise ValueError("an alumnus has a graduation year up to this year")
        if self.relationship == "current_student" and self.graduationYear < this_year:
            raise ValueError("a current student graduates this year or later")
        if len(ugc.squash(self.text)) < TEXT_MIN:
            raise ValueError(f"text must have at least {TEXT_MIN} characters")
        return self


class RatingsOut(BaseModel):
    overall: int
    placements: int
    faculty: int
    infrastructure: int
    hostel: int | None
    roi: int


class PublicReview(BaseModel):
    id: str
    authorName: str  # "Verified student" or initials ("A. K.")
    relationship: Relationship
    programme: str
    batch: str | None
    graduationYear: int
    ratings: RatingsOut
    title: str
    text: str
    pros: str | None
    cons: str | None
    publishedAt: str


class Averages(BaseModel):
    overall: float
    placements: float
    faculty: float
    infrastructure: float
    hostel: float | None  # null when no approved review rated the hostel
    roi: float


class Aggregate(BaseModel):
    count: int
    averages: Averages | None  # null when count is 0
    hostelCount: int  # approved reviews that rated the hostel
    distribution: dict[str, int]  # overall rating "1".."5" -> approved reviews


class PublicReviewsResponse(BaseModel):
    collegeSlug: str
    collegeName: str
    aggregate: Aggregate
    reviews: list[PublicReview]  # newest first
    total: int  # approved reviews (= aggregate.count)


class MyReview(BaseModel):
    id: str
    collegeSlug: str
    collegeName: str
    status: ugc.Status
    rejectionReason: str | None
    programme: str
    batch: str | None
    graduationYear: int
    relationship: Relationship
    ratings: RatingsOut
    title: str
    text: str
    pros: str | None
    cons: str | None
    showInitials: bool
    publicName: str
    createdAt: str
    updatedAt: str | None


class MyReviewsResponse(BaseModel):
    reviews: list[MyReview]
    consentText: str


class AdminReview(ugc.AdminCommon, MyReview):
    pass


class AdminReviewsResponse(BaseModel):
    reviews: list[AdminReview]
    counts: ugc.AdminCounts


class ReviewEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    programme: str | None = Field(default=None, max_length=120)
    title: str | None = Field(default=None, max_length=TITLE_MAX)
    text: str | None = Field(default=None, max_length=TEXT_MAX)
    pros: str | None = Field(default=None, max_length=PROS_MAX)
    cons: str | None = Field(default=None, max_length=PROS_MAX)
    redactPii: bool = False  # replace every flagged phone / e-mail / link / abusive word
    note: str | None = Field(default=None, max_length=ugc.REASON_MAX)


# ---------------------------------------------------------------- views
def _ratings(doc: dict[str, Any]) -> dict[str, Any]:
    raw = doc.get("ratings") if isinstance(doc.get("ratings"), dict) else {}
    return {k: raw.get(k) if isinstance(raw.get(k), int) else (None if k == "hostel" else 0) for k in RATING_KEYS}


def _public(doc_id: str, doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": doc_id, "authorName": ugc.public_name(doc), "relationship": doc.get("relationship") or "alumnus",
        "programme": doc.get("programme") or "", "batch": doc.get("batch"), "graduationYear": int(doc.get("graduationYear") or 0),
        "ratings": _ratings(doc), "title": doc.get("title") or "", "text": doc.get("text") or "",
        "pros": doc.get("pros"), "cons": doc.get("cons"), "publishedAt": str(doc.get("approvedAt") or doc.get("createdAt") or ""),
    }


def _mine(doc_id: str, doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": doc_id, "collegeSlug": doc.get("collegeSlug") or "", "collegeName": doc.get("collegeName") or "",
        "status": doc.get("status") or "pending", "rejectionReason": doc.get("rejectionReason"),
        "programme": doc.get("programme") or "", "batch": doc.get("batch"), "graduationYear": int(doc.get("graduationYear") or 0),
        "relationship": doc.get("relationship") or "alumnus", "ratings": _ratings(doc), "title": doc.get("title") or "",
        "text": doc.get("text") or "", "pros": doc.get("pros"), "cons": doc.get("cons"),
        "showInitials": doc.get("showInitials") is True, "publicName": ugc.public_name(doc),
        "createdAt": str(doc.get("createdAt") or ""), "updatedAt": doc.get("updatedAt"),
    }


def _admin_view(doc_id: str, doc: dict[str, Any]) -> dict[str, Any]:
    return {**_mine(doc_id, doc), **ugc.admin_common(doc_id, doc)}


def aggregate(docs: list[dict[str, Any]]) -> dict[str, Any]:
    """Counts and averages of approved reviews; ``averages`` is None when there are none (never invented)."""
    count = len(docs)
    distribution = {str(n): 0 for n in range(1, 6)}
    if not count:
        return {"count": 0, "averages": None, "hostelCount": 0, "distribution": distribution}
    ratings = [_ratings(d) for d in docs]
    for r in ratings:
        if 1 <= (r["overall"] or 0) <= 5:
            distribution[str(r["overall"])] += 1
    hostel = [r["hostel"] for r in ratings if r["hostel"]]
    averages = {k: round(sum(r[k] for r in ratings) / count, 2) for k in RATING_KEYS if k != "hostel"}
    averages["hostel"] = round(sum(hostel) / len(hostel), 2) if hostel else None
    return {"count": count, "averages": averages, "hostelCount": len(hostel), "distribution": distribution}


# ---------------------------------------------------------------- public
@router.get("/public/colleges/{slug}/reviews", response_model=PublicReviewsResponse)
def public_reviews(slug: str, response: Response, limit: int = Query(default=20, ge=1, le=100),
                   offset: int = Query(default=0, ge=0, le=10_000), db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    name = ugc.require_college(db, slug)
    rows = ugc.approved(db, REVIEWS, "collegeSlug", slug)
    rows.sort(key=lambda r: str(r[1].get("approvedAt") or r[1].get("createdAt") or ""), reverse=True)
    response.headers["Cache-Control"] = ugc.PUBLIC_CACHE
    return {"collegeSlug": slug, "collegeName": name, "aggregate": aggregate([d for _, d in rows]),
            "reviews": [_public(i, d) for i, d in rows[offset:offset + limit]], "total": len(rows)}


# ---------------------------------------------------------------- student
@router.post("/reviews", response_model=MyReview, status_code=201)
def submit_review(body: ReviewInput, request: Request, response: Response, user: CurrentUser = Depends(ugc.member),
                  db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    response.headers["Cache-Control"] = ugc.NO_STORE
    name = ugc.require_college(db, body.collegeSlug)
    ugc.check_ip(request)
    doc_id = review_id(user.user_id, body.collegeSlug)
    existing = get_doc(db, REVIEWS, doc_id)
    if existing is not None and existing.get("status") != "rejected":
        raise HTTPException(409, "You have already reviewed this college. Withdraw it first to write a new one.")
    consume(db, user.user_id, "reviews")
    texts = {"programme": ugc.squash(body.programme), "title": ugc.squash(body.title), "text": ugc.squash(body.text),
             "pros": ugc.squash(body.pros) or None, "cons": ugc.squash(body.cons) or None}
    stamp = iso(utcnow())
    action = "resubmitted" if existing else "submitted"
    doc = {
        "collegeSlug": body.collegeSlug, "collegeName": name, **texts, "batch": body.batch,
        "graduationYear": body.graduationYear, "relationship": body.relationship, "ratings": body.ratings.model_dump(),
        "consent": {"given": True, "text": CONSENT_TEXT, "at": stamp},
        **ugc.submission_meta(user, request, body.showInitials), "flags": ugc.scan(texts), "status": "pending",
        "rejectionReason": None, "approvedAt": None, "moderatedBy": None, "moderatedAt": None,
        "moderationLog": [*(existing or {}).get("moderationLog", []), ugc.log_entry(action, at=stamp)][-ugc.MAX_LOG:],
        "createdAt": stamp, "updatedAt": stamp,
    }
    ref = db.collection(REVIEWS).document(doc_id)
    if existing is None:
        ref.create(doc, timeout=DB_TIMEOUT)
    else:
        ref.set(doc, timeout=DB_TIMEOUT)
    return _mine(doc_id, doc)


@router.get("/me/reviews", response_model=MyReviewsResponse)
def my_reviews(response: Response, user: CurrentUser = Depends(ugc.member), db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    response.headers["Cache-Control"] = ugc.NO_STORE
    rows = sorted(query_eq(db, REVIEWS, "userId", user.user_id), key=lambda r: str(r[1].get("createdAt") or ""), reverse=True)
    return {"reviews": [_mine(i, d) for i, d in rows], "consentText": CONSENT_TEXT}


@router.delete("/me/reviews/{slug}", status_code=204)
def withdraw_review(slug: str, user: CurrentUser = Depends(ugc.member), db: SafeFirestore = Depends(get_db)) -> None:
    """The student withdraws (deletes) their review of a college, whatever its status."""
    doc_id = review_id(user.user_id, slug)
    if get_doc(db, REVIEWS, doc_id) is None:
        raise HTTPException(404, NOT_FOUND)
    db.collection(REVIEWS).document(doc_id).delete(timeout=DB_TIMEOUT)


# ---------------------------------------------------------------- admin
@router.get("/admin/community/reviews", response_model=AdminReviewsResponse)
def admin_reviews(response: Response, status: ugc.StatusFilter = Query(default="pending"),
                  collegeSlug: str | None = Query(default=None, max_length=80),  # noqa: N803 - query name in the contract
                  flagged: bool | None = None, limit: int = Query(default=100, ge=1, le=500),
                  _admin: CurrentAdmin = Depends(community_reader), db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    response.headers["Cache-Control"] = ugc.NO_STORE
    rows, counts = ugc.admin_list(db, REVIEWS, status, lambda d: not collegeSlug or d.get("collegeSlug") == collegeSlug,
                                  flagged, limit)
    return {"reviews": [_admin_view(i, d) for i, d in rows], "counts": counts}


@router.get("/admin/community/reviews/{review_id}", response_model=AdminReview)
def admin_review(review_id: str, response: Response, _admin: CurrentAdmin = Depends(community_reader),
                 db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    response.headers["Cache-Control"] = ugc.NO_STORE
    return _admin_view(review_id, ugc.load(db, REVIEWS, review_id, NOT_FOUND))


@router.post("/admin/community/reviews/{review_id}/moderate", response_model=AdminReview)
def moderate_review(review_id: str, body: ugc.ModerateInput, admin: CurrentAdmin = Depends(community_moderator),
                    db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    ugc.load(db, REVIEWS, review_id, NOT_FOUND)
    return _admin_view(review_id, ugc.moderate(db, REVIEWS, review_id, body, admin, NOT_FOUND))


def _check_edit(texts: dict[str, str | None]) -> None:
    if len(texts.get("title") or "") < TITLE_MIN or len(texts.get("text") or "") < 20 or len(texts.get("programme") or "") < 2:
        raise HTTPException(422, "Title, programme and text can't be emptied. Reject the review instead.")


@router.patch("/admin/community/reviews/{review_id}", response_model=AdminReview)
def edit_review(review_id: str, body: ReviewEdit, admin: CurrentAdmin = Depends(community_moderator),
                db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    ugc.load(db, REVIEWS, review_id, NOT_FOUND)
    changes = {k: v for k, v in body.model_dump(include=set(TEXT_FIELDS)).items() if v is not None}
    doc = ugc.edit(db, REVIEWS, review_id, admin, changes, TEXT_FIELDS, body.redactPii, body.note, NOT_FOUND, _check_edit)
    return _admin_view(review_id, doc)
