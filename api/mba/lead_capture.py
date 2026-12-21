"""Send an MBA student's request to the counselling CRM's Leads list (lead audit B8).

"Talk to my counsellor" requests from the MBA app were saved only in
``mbaCounsellorRequests`` (the MBA team's Requests screen) and never reached the
callers' Leads list. Each new request now also goes to the Java backend's public
lead endpoint, ``POST /api/leads/captureLead``, which keeps one lead per phone:
it creates the lead (and assigns a caller) or merges the request into it.

Best effort, server to server: a short timeout, every error logged and
swallowed, so a CRM hiccup never fails the student's request. Standard library
only (urllib), like the rest of this API's outbound calls.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.request
from typing import Any

log = logging.getLogger(__name__)

#: Override with LEADS_CAPTURE_URL (e.g. a staging backend); empty disables the hand-off.
DEFAULT_URL = "https://procounsellor-backend-1000407154647.asia-south1.run.app/api/leads/captureLead"
TIMEOUT_SECONDS = 4
NOTE_LIMIT = 300


def capture_url() -> str:
    return os.environ.get("LEADS_CAPTURE_URL", DEFAULT_URL).strip()


def lead_payload(*, phone: str | None, name: str | None, email: str | None, topic_label: str,
                 preferred_time: str | None, note: str | None, slug: str | None) -> dict[str, Any] | None:
    """The captureLead body for one request, or None without a phone number."""
    if not phone or not str(phone).strip():
        return None
    first, _, last = (name or "").strip().partition(" ")
    remark = [f"MBA app: counsellor request ({topic_label})"]
    if preferred_time:
        remark.append(f"Preferred time: {preferred_time}")
    if slug:
        remark.append(f"College: {slug}")
    if note and note.strip():
        text = " ".join(note.split())
        remark.append(f"Note: {text[:NOTE_LIMIT - 3] + '...' if len(text) > NOTE_LIMIT else text}")
    body: dict[str, Any] = {
        "phoneNumber": str(phone).strip(),
        "source": "mba_app",
        "interestedCourseName": "MBA",
        "remarks": ". ".join(remark),
    }
    if first:
        body["firstName"] = first
    if last.strip():
        body["lastName"] = last.strip()
    if email:
        body["email"] = email
    return body


def popup_lead_payload(*, phone: str, name: str | None, email: str | None, popup_label: str,
                       colleges: list[str], percentile: float | None, page: str | None) -> dict[str, Any] | None:
    """The captureLead body for a website pop-up enquiry (``enquiries.py``), source ``mba_popup``."""
    remark = [f"MBA website pop-up: {popup_label}"]
    if colleges:
        remark.append(f"Colleges: {', '.join(colleges)}")
    if percentile is not None:
        remark.append(f"CAT percentile: {percentile:g}")
    if page:
        remark.append(f"Page: {page}")
    body = lead_payload(phone=phone, name=name, email=email, topic_label="", preferred_time=None, note=None, slug=None)
    if body is None:
        return None
    text = ". ".join(remark)
    body.update(source="mba_popup", remarks=text[:NOTE_LIMIT - 3] + "..." if len(text) > NOTE_LIMIT else text)
    return body


def send_to_leads(body: dict[str, Any] | None) -> bool:
    """POST the lead; True when the backend accepted it. Never raises."""
    url = capture_url()
    if not body or not url:
        return False
    try:
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310 (fixed https URL)
            return 200 <= response.status < 300
    except Exception as exc:  # the request is saved either way; the CRM copy is best effort
        log.warning("MBA request could not be sent to Leads: %s", type(exc).__name__)
        return False
