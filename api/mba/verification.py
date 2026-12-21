"""CAT College Predictor 2.0 Verification Dashboard: ``GET /api/v1/mba/admin/verification``
(contract: docs/mba-api.md → "Predictor verification").

Serves the bundled data/mba/verification.json written by scripts/mba/build_verification.py (per-college
verification status, per-field sources and staleness, cross-file conflicts, boundary-check result). The file is
read at request time, so a redeploy with a rebuilt file is all an update needs. A missing or unreadable file is
not an error: the response is an empty college list with a ``message``. Read-only; role: ``content`` or
``analytics`` (admin_roles.py).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Response

from api.auth import CurrentAdmin

from .admin_roles import verification_reader
from .admission_criteria_models import ADMISSION_BATCH, DATA_DIR

log = logging.getLogger(__name__)
router = APIRouter(prefix="/admin")

VERIFICATION_PATH: Path = DATA_DIR / "verification.json"
NO_STORE = "private, no-store"


def _empty(message: str) -> dict[str, Any]:
    return {"generatedAt": None, "currentAdmissionBatch": ADMISSION_BATCH, "colleges": [], "summary": None,
            "conflicts": [], "boundaryChecks": None, "message": message}


def load_verification(path: Path | None = None) -> dict[str, Any]:
    path = path or VERIFICATION_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _empty("No verification data has been built yet (run scripts/mba/build_verification.py).")
    except (OSError, ValueError):
        log.exception("verification.json unreadable")
        return _empty("The verification data file could not be read.")
    if not isinstance(data, dict) or not isinstance(data.get("colleges"), list):
        return _empty("The verification data file has an unexpected shape.")
    return data


@router.get("/verification")
def get_verification(response: Response, _admin: CurrentAdmin = Depends(verification_reader)) -> dict[str, Any]:
    response.headers["Cache-Control"] = NO_STORE
    return load_verification()
