"""Past IIM CAT cut-offs per admission batch: data/mba/cutoff-archive/<slug>.json.

One file per IIM, one entry per admission batch in ``ARCHIVE_BATCHES`` (2021-23 ... 2026-28). Kept apart from
data/mba/programs/*.json so the tools' latest-batch logic is unaffected; nothing here is served by the API yet.

Rules the model enforces:
- every batch is listed, in order, exactly once; ``catYear`` is the CAT taken for that batch;
- ``found`` batches carry records and an official IIM source (an iim*.ac.in / iim*.edu.in page or PDF, or
  NITIE's site for IIM Mumbai before it became an IIM) with a verbatim quote. An Internet Archive copy is
  cited in ``archiveUrl`` next to the original ``url``;
- ``missing`` batches carry no records and say why (``missingReason``) - values are never estimated;
- ``no_percentile_minimum`` batches cite the official document that states no percentile minimum;
- each record has at least one threshold, and no two records share category / PwD / gender / programme /
  work-experience condition within a batch.

See data/mba/SOURCES.md section 12.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from api.mba.program_models import SLUG_RE, Category, Gender, OfficialSource, Percentile

ARCHIVE_DIR = Path(__file__).resolve().parents[2] / "data" / "mba" / "cutoff-archive"
PROGRAMS_DIR = Path(__file__).resolve().parents[2] / "data" / "mba" / "programs"

ARCHIVE_BATCHES: tuple[str, ...] = ("2021-23", "2022-24", "2023-25", "2024-26", "2025-27", "2026-28")

# Official hosts: the IIMs' own domains (incl. CAT/CAP/JAP sub-sites such as cap2024.iimbg.ac.in) and NITIE,
# which became IIM Mumbai in 2023.
OFFICIAL_HOST_RE = re.compile(r"(^|\.)(iim[a-z]*|nitie)\.(ac|edu)\.in$")
ARCHIVE_URL_RE = re.compile(r"^https?://web\.archive\.org/web/(\d{14})[a-z_]*/(.+)$")

BatchStatus = Literal["found", "missing", "no_percentile_minimum"]
# published_minimum: the minimum percentiles the policy sets for shortlisting (most IIMs).
# applied_cutoff: the cut-offs the IIM says it actually applied for that batch (e.g. IIMB's annexure).
CutoffType = Literal["published_minimum", "applied_cutoff"]


def is_official_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return bool(OFFICIAL_HOST_RE.search(host))


class ArchiveSource(OfficialSource):
    archiveUrl: str | None = None  # Internet Archive copy of ``url`` when that is what was read
    # The day ``url`` was found gone from the IIM's site (HTTP 404, or a redirect to
    # its home page). The archived copy then becomes the link to follow.
    offlineSince: str | None = None

    @model_validator(mode="after")
    def _official(self) -> "ArchiveSource":
        if not is_official_url(self.url):
            raise ValueError(f"source url is not an official IIM host: {self.url}")
        if not (self.quote or "").strip():
            raise ValueError(f"source needs a verbatim quote: {self.url}")
        if self.offlineSince is not None:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", self.offlineSince):
                raise ValueError(f"offlineSince must be YYYY-MM-DD: {self.offlineSince}")
            if self.archiveUrl is None:
                raise ValueError(f"an offline source needs an archived copy: {self.url}")
        if self.archiveUrl is not None:
            m = ARCHIVE_URL_RE.match(self.archiveUrl)
            if not m:
                raise ValueError(f"archiveUrl must be a web.archive.org/web/<timestamp>/ URL: {self.archiveUrl}")
            original = re.sub(r"^https?://(www\.)?", "", m.group(2)).split("?")[0].rstrip("/").lower()
            cited = re.sub(r"^https?://(www\.)?", "", self.url).split("?")[0].rstrip("/").lower()
            if original.replace(":80", "") != cited.replace(":80", ""):
                raise ValueError(f"archiveUrl {self.archiveUrl} is not a copy of {self.url}")
        return self


class ArchiveCutoff(BaseModel):
    model_config = ConfigDict(extra="forbid")

    programCode: str | None = None  # None = the institute's flagship programme (first in programs/<slug>.json)
    category: Category
    pwd: bool = False
    gender: Gender | None = None
    minWorkExMonths: int | None = Field(default=None, ge=1, le=600)
    overall: float | None = Percentile
    varc: float | None = Percentile
    dilr: float | None = Percentile
    qa: float | None = Percentile
    notes: str | None = None

    @model_validator(mode="after")
    def _some_threshold(self) -> "ArchiveCutoff":
        if all(v is None for v in (self.overall, self.varc, self.dilr, self.qa)):
            raise ValueError("archive cut-off record without any threshold")
        return self

    def key(self) -> tuple:
        return (self.programCode, self.category, self.pwd, self.gender, self.minWorkExMonths)


class ArchiveBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch: str
    catYear: int
    status: BatchStatus
    cutoffType: CutoffType | None = None
    records: list[ArchiveCutoff] = Field(default_factory=list)
    source: ArchiveSource | None = None
    extraSources: list[ArchiveSource] = Field(default_factory=list)
    missingReason: str | None = None
    notes: str | None = None

    @field_validator("batch")
    @classmethod
    def _known_batch(cls, value: str) -> str:
        if value not in ARCHIVE_BATCHES:
            raise ValueError(f"batch {value!r} is not one of {ARCHIVE_BATCHES}")
        return value

    @model_validator(mode="after")
    def _consistent(self) -> "ArchiveBatch":
        if self.catYear != int(self.batch[:4]) - 1:
            raise ValueError(f"{self.batch}: catYear should be {int(self.batch[:4]) - 1}")
        if self.status == "found":
            if not self.records or self.source is None or self.cutoffType is None:
                raise ValueError(f"{self.batch}: a found batch needs records, cutoffType and source")
            if self.missingReason:
                raise ValueError(f"{self.batch}: a found batch has no missingReason")
        elif self.status == "missing":
            if self.records or self.cutoffType is not None:
                raise ValueError(f"{self.batch}: a missing batch holds no records")
            if not (self.missingReason or "").strip():
                raise ValueError(f"{self.batch}: a missing batch needs missingReason")
        else:  # no_percentile_minimum
            if self.records or self.source is None or not (self.notes or "").strip():
                raise ValueError(f"{self.batch}: no_percentile_minimum needs source and notes, no records")
        keys = [r.key() for r in self.records]
        if len(keys) != len(set(keys)):
            raise ValueError(f"{self.batch}: duplicate cut-off records")
        for key in keys:
            if key[-1] is not None and key[:-1] + (None,) not in keys:
                raise ValueError(f"{self.batch}: work-experience record {key} has no unconditional sibling")
        return self


class CutoffArchive(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str = Field(pattern=SLUG_RE.pattern)
    name: str = Field(min_length=1)
    note: str | None = None
    batches: list[ArchiveBatch]

    @model_validator(mode="after")
    def _all_batches(self) -> "CutoffArchive":
        got = tuple(b.batch for b in self.batches)
        if got != ARCHIVE_BATCHES:
            raise ValueError(f"{self.slug}: batches must be exactly {ARCHIVE_BATCHES} in order, got {got}")
        return self


def load_archives() -> dict[str, CutoffArchive]:
    out: dict[str, CutoffArchive] = {}
    for path in sorted(ARCHIVE_DIR.glob("*.json")):
        archive = CutoffArchive.model_validate(json.loads(path.read_text(encoding="utf-8")))
        if archive.slug != path.stem:
            raise ValueError(f"{path.name}: slug {archive.slug!r} does not match the file name")
        out[archive.slug] = archive
    return out


def validate_all() -> list[str]:
    """Cross-file checks: every archive belongs to a known IIM and uses its programme codes."""
    problems: list[str] = []
    for slug, archive in load_archives().items():
        program_file = PROGRAMS_DIR / f"{slug}.json"
        if not program_file.exists():
            problems.append(f"{slug}: no data/mba/programs/{slug}.json")
            continue
        codes = {p["code"] for p in json.loads(program_file.read_text(encoding="utf-8"))["programs"]}
        for batch in archive.batches:
            for rec in batch.records:
                if rec.programCode is not None and rec.programCode not in codes:
                    problems.append(f"{slug} {batch.batch}: programCode {rec.programCode!r} not in {sorted(codes)}")
    return problems
