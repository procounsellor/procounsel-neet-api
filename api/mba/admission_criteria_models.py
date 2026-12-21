"""CAT College Predictor 2.0: what each college requires for the 2027-29 (CAT 2026) admission.

One file per college, data/mba/admission-criteria/<slug>.json, listed in data/mba/predictor-roster.json.
These files are the single normalised source of truth the website predictor reads (via its snapshot
generator); the API serves only their verification summary (api/mba/verification.py, built by
scripts/mba/build_verification.py). See data/mba/SOURCES.md, "Admission criteria".

A criterion says what kind of figure it is and which gate it guards:
- ``min_percentile``: a published minimum CAT percentile (overall and/or sectional);
- ``past_closing_percentile``: the percentile at which a past batch closed (a reference, not a rule);
- ``composite_cutoff``: a cut-off on the institute's own composite score, never a CAT percentile, so it
  carries ``metric``, ``scale`` and ``value`` and no percentile fields;
- ``none``: the institute states explicitly that no percentile figure applies (e.g. IIM Bangalore 2027-29).

``batch`` is the batch the figure was published for. It can be older than ``admissionBatch`` (2027-29);
the website labels such figures as last year's. ``verified`` means the figure was read in the official
source quoted in ``quote``; an unverified criterion must say why in ``note``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DATA_DIR = Path(__file__).resolve().parents[2] / "data" / "mba"
CRITERIA_DIR = DATA_DIR / "admission-criteria"
ROSTER_PATH = DATA_DIR / "predictor-roster.json"

ADMISSION_BATCH = "2027-29"
CAT_YEAR = 2026

BATCH_RE = re.compile(r"^(\d{4})-(\d{2})$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,60}$")

Segment = Literal["iim", "government", "private", "international"]
Kind = Literal["min_percentile", "past_closing_percentile", "composite_cutoff", "none"]
Gate = Literal["minimum_eligibility", "shortlist", "admission"]
Category = Literal["General", "EWS", "NC-OBC", "SC", "ST", "All"]
Gender = Literal["Male", "Female", "Transgender"]

Percentile = Field(default=None, ge=0, le=100)
PERCENTILE_FIELDS = ("overall", "varc", "dilr", "qa")
COMPOSITE_FIELDS = ("metric", "scale", "value")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Source(Strict):
    title: str = Field(min_length=3)
    url: str = Field(pattern=r"^https://\S+$")
    retrievedAt: str = Field(pattern=DATE_RE.pattern)


class AcademicMinimums(Strict):
    graduationPct: float | None = Field(default=None, gt=0, le=100)
    reservedGraduationPct: float | None = Field(default=None, gt=0, le=100)
    otherRules: list[str] = Field(default_factory=list)
    finalYearAllowed: bool | None = None
    source: Source
    quote: str | None = None  # verbatim evidence where we hold it


class Criterion(Strict):
    kind: Kind
    gate: Gate
    batch: str
    category: Category
    pwd: bool | None = None  # None = applies whatever the PwD status
    gender: Gender | None = None  # None = applies to every gender
    minWorkExMonths: int | None = Field(default=None, ge=1, le=600)
    overall: float | None = Percentile
    varc: float | None = Percentile
    dilr: float | None = Percentile
    qa: float | None = Percentile
    metric: str | None = None
    scale: float | None = Field(default=None, gt=0)
    value: float | None = Field(default=None, ge=0)
    source: Source
    quote: str | None = None
    verified: bool
    note: str | None = None

    @field_validator("batch")
    @classmethod
    def _batch(cls, v: str) -> str:
        m = BATCH_RE.match(v)
        if not m or (int(m.group(1)) + 2) % 100 != int(m.group(2)):
            raise ValueError(f"batch {v!r} must look like 2027-29")
        return v

    @model_validator(mode="after")
    def _shape(self) -> "Criterion":
        pct = [getattr(self, f) for f in PERCENTILE_FIELDS]
        comp = [getattr(self, f) for f in COMPOSITE_FIELDS]
        if self.kind == "composite_cutoff":
            if any(v is None for v in comp):
                raise ValueError("a composite_cutoff needs metric, scale and value")
            if any(v is not None for v in pct):
                raise ValueError("a composite_cutoff has no overall/varc/dilr/qa percentile")
            if self.value > self.scale:  # type: ignore[operator]
                raise ValueError(f"composite value {self.value} is above its scale {self.scale}")
        else:
            if any(v is not None for v in comp):
                raise ValueError(f"metric/scale/value belong to composite_cutoff, not {self.kind}")
            if self.kind == "none":
                if any(v is not None for v in pct):
                    raise ValueError("kind 'none' carries no figures")
            elif all(v is None for v in pct):
                raise ValueError(f"{self.kind} needs at least one percentile")
        if self.verified and not (self.quote and self.quote.strip()):
            raise ValueError("a verified criterion needs a verbatim quote")
        if not self.verified and not (self.note and self.note.strip()):
            raise ValueError("an unverified criterion must say why in note")
        return self


class AdmissionCriteria(Strict):
    slug: str = Field(pattern=SLUG_RE.pattern)
    name: str = Field(min_length=3)
    segment: Segment
    programme: str = Field(min_length=2)
    admissionBatch: Literal["2027-29"]
    catYear: Literal[2026]
    acceptsCat: bool | None
    acceptsCatSource: Source | None
    otherExams: list[str] = Field(default_factory=list)
    academicMinimums: AcademicMinimums | None
    criteria: list[Criterion]
    noCutoffReason: str | None
    lastReviewedAt: str = Field(pattern=DATE_RE.pattern)
    staleAfterDays: Literal[400]
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _consistent(self) -> "AdmissionCriteria":
        if self.acceptsCat is not None and self.acceptsCatSource is None:
            raise ValueError("acceptsCat true/false needs acceptsCatSource")
        if not self.criteria and not (self.noCutoffReason and self.noCutoffReason.strip()):
            raise ValueError("a college without criteria needs noCutoffReason")
        if self.criteria and self.noCutoffReason is not None:
            raise ValueError("noCutoffReason is only for colleges without criteria")
        if self.acceptsCat is False and self.criteria:
            raise ValueError("a college that does not accept CAT has no CAT criteria")
        seen = set()
        for c in self.criteria:
            key = (c.kind, c.gate, c.batch, c.category, c.pwd, c.gender, c.minWorkExMonths)
            if key in seen:
                raise ValueError(f"duplicate criterion {key}")
            seen.add(key)
        return self


class RosterEntry(Strict):
    slug: str = Field(pattern=SLUG_RE.pattern)
    segment: Segment
    profileSlug: str | None = None
    dubaiSlug: str | None = None
    displayOrder: int = Field(ge=1)


def load_roster(path: Path = ROSTER_PATH) -> list[RosterEntry]:
    entries = [RosterEntry.model_validate(e) for e in json.loads(path.read_text(encoding="utf-8"))]
    slugs = [e.slug for e in entries]
    if len(slugs) != len(set(slugs)):
        raise ValueError("duplicate slug in predictor roster")
    orders = [e.displayOrder for e in entries]
    if len(orders) != len(set(orders)):
        raise ValueError("duplicate displayOrder in predictor roster")
    return entries


def load_criteria(path: Path) -> AdmissionCriteria:
    doc = AdmissionCriteria.model_validate(json.loads(path.read_text(encoding="utf-8")))
    if doc.slug != path.stem:
        raise ValueError(f"{path.name}: slug {doc.slug!r} does not match the file name")
    return doc


def load_all(directory: Path = CRITERIA_DIR) -> dict[str, AdmissionCriteria]:
    return {p.stem: load_criteria(p) for p in sorted(directory.glob("*.json"))}
