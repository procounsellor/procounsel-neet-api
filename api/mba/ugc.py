"""Shared rules for student-written public content: college reviews and college/exam Q&A
(contract: docs/mba-api.md -> "College reviews and Q&A").

Everything here is pre-moderated: a submission is saved ``status: "pending"`` and only ``approved`` items are ever
returned by the public endpoints. Moderators (capability ``community``) approve or reject with a reason, can edit
personal data out, and every action lands in the item's ``moderationLog`` (who, role, when, reason, fields).

* Who may post: ``member`` = a logged-in ProCounsellor student account (the Java login JWT, resolved from ``users``:
  role ``mbaStudent`` or ``user``). Counsellors and school accounts get 403 (no reviews of colleges they sell).
* Privacy: the public never sees a userId, phone, e-mail or IP. The author shows as "Verified student", or as their
  initials ("A. K.") only when they ticked ``showInitials``. The submitter's IP is kept only as a salted hash
  (``rate_limit.ip_hash``), for abuse checks.
* Detection: ``scan`` flags phone numbers, e-mail addresses, links, "message me on WhatsApp" and abusive words for the
  moderator (the same patterns as the community doubts filter). Flags never block a submission; an item with a phone
  or e-mail flag cannot be approved until the moderator edits it out (``PII_BLOCKING``).
* Rate limits: per student per India-time day + a short cooldown (``community.consume``, ``mbaCommunityUsage``), and an
  in-memory per-IP token bucket.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from api.auth import CurrentAdmin, CurrentUser, require_roles
from api.db import SafeFirestore

from . import leaderboard
from .colleges import bundled_colleges
from .community import _ABUSIVE, _CONTACT, _DIGIT_RUN, _EMAIL, _URL
from .models import EXAM_IDS
from .programs import load_institutes
from .rate_limit import TokenBucket, client_ip, ip_hash
from .store import get_doc, iso, occ_update, query_eq, stream_all, utcnow

DATA_DIR = Path(__file__).resolve().parents[2] / "data" / "mba"

# A logged-in student account (Java login JWT -> ``users``). Tests override this dependency.
member = require_roles("mbaStudent", "user")

Status = Literal["pending", "approved", "rejected"]
StatusFilter = Literal["pending", "approved", "rejected", "all"]
FlagKind = Literal["phone", "email", "url", "contact", "profanity"]
PII_BLOCKING = frozenset({"phone", "email"})  # must be edited out before approval
REDACT_KINDS = {"phone": "[removed]", "email": "[removed]", "url": "[removed]", "profanity": "****"}
PUBLIC_NAME = "Verified student"
STAFF_NAME = "ProCounsel team"
MAX_LOG = 50
REASON_MIN, REASON_MAX = 3, 300
PUBLIC_CACHE = "public, max-age=300, s-maxage=300, stale-while-revalidate=60"
NO_STORE = "private, no-store"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,79}$")

# Per IP (in memory, per serverless instance): 10 submissions at once, then one a minute.
UGC_IP_BUCKET = TokenBucket(capacity=10, refill_per_second=1 / 60)


# ---------------------------------------------------------------- models
class Flag(BaseModel):
    kind: FlagKind
    field: str
    match: str  # the matched text, so the Admin panel can highlight it


class LogEntry(BaseModel):
    action: str  # submitted | resubmitted | approved | rejected | edited | staff_answer
    by: str | None  # admin id (null for the student's own submission)
    role: str | None
    at: str
    reason: str | None
    fields: list[str] | None


class ModerateInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    action: Literal["approve", "reject"]
    reason: str | None = Field(default=None, max_length=REASON_MAX)  # required to reject; shown to the student


# ---------------------------------------------------------------- colleges and exams
@lru_cache(maxsize=1)
def _static_colleges() -> dict[str, str]:
    """slug -> name for every college ProCounsel lists: bundled colleges, IIM seed files and the predictor roster."""
    found: dict[str, str] = {slug: row["name"] for slug, row in bundled_colleges().items()}
    for path in sorted((DATA_DIR / "programs").glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("slug"), str):
            found.setdefault(data["slug"], str(data.get("name") or data["slug"]))
    try:
        roster = json.loads((DATA_DIR / "predictor-roster.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        roster = []
    for row in roster if isinstance(roster, list) else []:
        for key in ("slug", "profileSlug", "dubaiSlug"):
            slug = row.get(key) if isinstance(row, dict) else None
            if isinstance(slug, str) and SLUG_RE.match(slug):
                found.setdefault(slug, slug)
    return found


def known_colleges(db: SafeFirestore) -> dict[str, str]:
    """slug -> name. IIMs in Firestore (``mbaPrograms``) win over the bundled files."""
    return {**_static_colleges(), **{slug: inst.name for slug, inst in load_institutes(db).items()}}


def require_college(db: SafeFirestore, slug: str) -> str:
    """The college's name; 404 for a slug ProCounsel does not list."""
    name = known_colleges(db).get(slug) if SLUG_RE.match(slug or "") else None
    if name is None:
        raise HTTPException(404, "College not found.")
    return name


def require_exam(exam_id: str) -> str:
    if exam_id not in EXAM_IDS:
        raise HTTPException(404, "Exam not found.")
    return exam_id


# ---------------------------------------------------------------- text
def squash(text: str | None) -> str:
    """Trim, normalise newlines (at most one blank line) and runs of spaces."""
    return re.sub(r"[ \t]+", " ", re.sub(r"\n{3,}", "\n\n", (text or "").replace("\r\n", "\n"))).strip()


def scan(fields: dict[str, str | None]) -> list[dict[str, str]]:
    """Flags for the moderator: phone numbers, e-mails, links, off-platform contact requests, abusive words."""
    flags: list[dict[str, str]] = []

    def add(kind: str, field: str, match: str) -> None:
        item = {"kind": kind, "field": field, "match": match.strip()}
        if item["match"] and item not in flags:
            flags.append(item)

    for field, text in fields.items():
        if not text:
            continue
        emails = [m.group(0) for m in _EMAIL.finditer(text)]
        for email in emails:
            add("email", field, email)
        for m in _DIGIT_RUN.finditer(text):
            if re.search(r"(?:91)?[6-9]\d{9}", re.sub(r"\D", "", m.group(0))):
                add("phone", field, m.group(0))
        for m in _URL.finditer(text):
            if not any(m.group(0) in email for email in emails):  # "gmail.com" inside an e-mail is the e-mail
                start = text.rfind(" ", 0, m.start()) + 1
                end = text.find(" ", m.end())
                add("url", field, text[start:end if end >= 0 else len(text)].rstrip(".,;:!?)"))
        for m in _CONTACT.finditer(text):
            add("contact", field, m.group(0))
        for m in re.finditer(r"\S+", text):
            if re.sub(r"[^a-z]", "", m.group(0).lower()) in _ABUSIVE:
                add("profanity", field, m.group(0))
    return flags


def redact(fields: dict[str, str | None], flags: list[dict[str, str]]) -> dict[str, str | None]:
    """Replace flagged phone numbers, e-mails, links and abusive words with placeholders."""
    out = dict(fields)
    for flag in sorted(flags, key=lambda f: -len(f["match"])):  # longest first, so a URL inside an e-mail can't split it
        placeholder = REDACT_KINDS.get(flag["kind"])
        text = out.get(flag["field"])
        if placeholder and text:
            out[flag["field"]] = text.replace(flag["match"], placeholder)
    return out


def flag_kinds(doc: dict[str, Any]) -> set[str]:
    return {str(f.get("kind")) for f in doc.get("flags") or [] if isinstance(f, dict)}


# ---------------------------------------------------------------- authors
def initials(user: CurrentUser) -> str | None:
    """"A. K." from the account's first and last name (letters only), or None."""
    profile = user.profile or {}
    letters = []
    for key in ("firstName", "lastName"):
        name = leaderboard.clean_name(str(profile.get(key) or ""))
        first = next((c for c in name if c.isalpha()), "")
        if first:
            letters.append(first.upper() + ".")
    return " ".join(letters) or None


def public_name(doc: dict[str, Any]) -> str:
    if doc.get("by") == "staff":
        return STAFF_NAME
    return str(doc.get("authorInitials")) if doc.get("showInitials") and doc.get("authorInitials") else PUBLIC_NAME


def submission_meta(user: CurrentUser, request: Request, show_initials: bool) -> dict[str, Any]:
    """Author + abuse-check fields stored with every student submission (never returned publicly)."""
    return {"userId": user.user_id, "authorInitials": initials(user), "showInitials": bool(show_initials),
            "ipHash": ip_hash(client_ip(request))}


def check_ip(request: Request) -> None:
    UGC_IP_BUCKET.check(client_ip(request), "Too many posts from this network. Please try again in a few minutes.")


# ---------------------------------------------------------------- moderation
def log_entry(action: str, admin: CurrentAdmin | None = None, reason: str | None = None,
              fields: list[str] | None = None, at: str | None = None) -> dict[str, Any]:
    return {"action": action, "by": admin.admin_id if admin else None, "role": admin.role if admin else None,
            "at": at or iso(utcnow()), "reason": reason, "fields": fields}


def _append(doc: dict[str, Any], entry: dict[str, Any]) -> list[dict[str, Any]]:
    log = [e for e in doc.get("moderationLog") or [] if isinstance(e, dict)]
    return [*log, entry][-MAX_LOG:]


def new_log(action: str, at: str) -> list[dict[str, Any]]:
    return [log_entry(action, at=at)]


def moderate(db: SafeFirestore, collection: str, doc_id: str, body: ModerateInput, admin: CurrentAdmin,
             not_found: str, before_approve: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """Approve or reject (reason required) one item; returns the updated document."""
    reason = squash(body.reason) or None
    if body.action == "reject" and (reason is None or len(reason) < REASON_MIN):
        raise HTTPException(422, "Write a short reason for the rejection (the student sees it).")

    def mutate(current: dict[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any]]:
        if current is None:
            raise HTTPException(404, not_found)
        if body.action == "approve":
            blocking = sorted(flag_kinds(current) & PII_BLOCKING)
            if blocking:
                raise HTTPException(409, f"Edit out the {' and '.join(blocking)} before approving.")
            if before_approve:
                before_approve(current)
        stamp = iso(utcnow())
        status = "approved" if body.action == "approve" else "rejected"
        fields = {
            "status": status, "rejectionReason": reason if status == "rejected" else None,
            "approvedAt": stamp if status == "approved" else None, "moderatedBy": admin.admin_id, "moderatedAt": stamp,
            "updatedAt": stamp, "moderationLog": _append(current, log_entry(status, admin, reason, at=stamp)),
        }
        return fields, {**current, **fields}

    return occ_update(db, collection, doc_id, mutate)


def edit(db: SafeFirestore, collection: str, doc_id: str, admin: CurrentAdmin, changes: dict[str, str | None],
         text_fields: tuple[str, ...], redact_pii: bool, note: str | None, not_found: str,
         check: Callable[[dict[str, str | None]], None] | None = None) -> dict[str, Any]:
    """Moderator edit: replace text fields and/or redact the flagged personal data, then re-scan.

    The log records which fields changed, never the removed text (that would keep the personal data)."""

    def mutate(current: dict[str, Any] | None) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        if current is None:
            raise HTTPException(404, not_found)
        texts: dict[str, str | None] = {f: current.get(f) for f in text_fields}
        texts.update({k: (squash(v) or None) for k, v in changes.items()})
        if redact_pii:
            texts = redact(texts, scan(texts))
        if check:
            check(texts)
        changed = [f for f in text_fields if texts.get(f) != current.get(f)]
        if not changed:
            return None, current
        stamp = iso(utcnow())
        fields = {**{f: texts[f] for f in changed}, "flags": scan(texts), "updatedAt": stamp,
                  "moderationLog": _append(current, log_entry("edited", admin, squash(note) or None, changed, stamp))}
        return fields, {**current, **fields}

    return occ_update(db, collection, doc_id, mutate)


def admin_list(db: SafeFirestore, collection: str, status: str, keep: Callable[[dict[str, Any]], bool],
               flagged: bool | None, limit: int) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, int]]:
    """Items in one status (oldest pending first, else newest first) + counts per status."""
    docs = [(i, d) for i, d in stream_all(db, collection) if keep(d)]
    counts = {s: sum(1 for _, d in docs if (d.get("status") or "pending") == s) for s in ("pending", "approved", "rejected")}
    counts["flagged"] = sum(1 for _, d in docs if (d.get("status") or "pending") == "pending" and d.get("flags"))
    rows = [(i, d) for i, d in docs if status == "all" or (d.get("status") or "pending") == status]
    if flagged is not None:
        rows = [(i, d) for i, d in rows if bool(d.get("flags")) == flagged]
    rows.sort(key=lambda r: str(r[1].get("createdAt") or ""), reverse=status != "pending")
    return rows[:limit], counts


def approved(db: SafeFirestore, collection: str, field: str, value: str) -> list[tuple[str, dict[str, Any]]]:
    return [(i, d) for i, d in query_eq(db, collection, field, value) if d.get("status") == "approved"]


def load(db: SafeFirestore, collection: str, doc_id: str, not_found: str) -> dict[str, Any]:
    doc = get_doc(db, collection, doc_id) if re.match(r"^[A-Za-z0-9_-]{1,80}$", doc_id or "") else None
    if doc is None:
        raise HTTPException(404, not_found)
    return doc


def admin_common(doc_id: str, doc: dict[str, Any]) -> dict[str, Any]:
    """Moderation fields every admin view carries (the userId is shown to moderators, never publicly)."""
    return {
        "id": doc_id, "status": doc.get("status") or "pending", "userId": doc.get("userId"),
        "publicName": public_name(doc), "authorInitials": doc.get("authorInitials"),
        "showInitials": doc.get("showInitials") is True, "ipHash": doc.get("ipHash"),
        "flags": [f for f in doc.get("flags") or [] if isinstance(f, dict)],
        "rejectionReason": doc.get("rejectionReason"), "moderatedBy": doc.get("moderatedBy"),
        "moderatedAt": doc.get("moderatedAt"), "approvedAt": doc.get("approvedAt"),
        "createdAt": str(doc.get("createdAt") or ""), "updatedAt": doc.get("updatedAt"),
        "moderationLog": [e for e in doc.get("moderationLog") or [] if isinstance(e, dict)],
    }


class AdminCommon(BaseModel):
    id: str
    status: Status
    userId: str | None
    publicName: str
    authorInitials: str | None
    showInitials: bool
    ipHash: str | None
    flags: list[Flag]
    rejectionReason: str | None
    moderatedBy: str | None
    moderatedAt: str | None
    approvedAt: str | None
    createdAt: str
    updatedAt: str | None
    moderationLog: list[LogEntry]


class AdminCounts(BaseModel):
    pending: int
    approved: int
    rejected: int
    flagged: int  # pending items with at least one flag
