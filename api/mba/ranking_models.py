"""NIRF Management rankings: data/mba/rankings/nirf-management-<year>.json.

One file per India Rankings edition, read from the official nirfindia.org ranking page (or the Internet Archive's
copy of it, cited next to the original URL). Each ranked institute may name the data/mba slugs it corresponds
to; a slug is filled only where the match is certain, and ``match: "parent"`` marks rows where NIRF ranks the
parent IIT/university of the slugged school. Nothing here is served by the API yet. See data/mba/SOURCES.md §11.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, model_validator

from api.mba.program_models import SLUG_RE, OfficialSource

MBA_DIR = Path(__file__).resolve().parents[2] / "data" / "mba"
RANKINGS_DIR = MBA_DIR / "rankings"
# Every data/mba collection that names an institute by slug.
SLUG_DIRS = ("programs", "colleges", "cat-cutoffs", "admission-criteria")

ARCHIVE_URL_RE = re.compile(r"^https?://web\.archive\.org/web/\d{14}[a-z_]*/(.+)$")


class NirfSource(OfficialSource):
    archiveUrl: str | None = None

    @model_validator(mode="after")
    def _nirf(self) -> "NirfSource":
        if (urlparse(self.url).hostname or "").lower() not in ("www.nirfindia.org", "nirfindia.org"):
            raise ValueError(f"NIRF source must be nirfindia.org: {self.url}")
        if not (self.quote or "").strip():
            raise ValueError("NIRF source needs the page heading as quote")
        if self.archiveUrl is not None:
            m = ARCHIVE_URL_RE.match(self.archiveUrl)
            if not m or m.group(1) != self.url:
                raise ValueError(f"archiveUrl {self.archiveUrl} is not an Internet Archive copy of {self.url}")
        return self


class ReleaseSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1)
    url: str = Field(pattern=r"^https?://")
    retrievedAt: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")


class NirfParameters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    TLR: float = Field(ge=0, le=100)
    RPC: float = Field(ge=0, le=100)
    GO: float = Field(ge=0, le=100)
    OI: float = Field(ge=0, le=100)
    PERCEPTION: float = Field(ge=0, le=100)


class NirfRankRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rank: int = Field(ge=1, le=100)
    nirfInstituteId: str = Field(pattern=r"^IR-M-[A-Z]-\d+$")
    name: str = Field(min_length=1)
    city: str = Field(min_length=1)
    state: str = Field(min_length=1)
    score: float = Field(ge=0, le=100)
    parameters: NirfParameters
    dataSubmittedPdf: str | None = Field(default=None, pattern=r"^https://www\.nirfindia\.org/")
    slugs: list[str] = Field(default_factory=list)
    match: Literal["institute", "parent"] | None = None
    matchNote: str | None = None

    @model_validator(mode="after")
    def _mapping(self) -> "NirfRankRow":
        for slug in self.slugs:
            if not SLUG_RE.match(slug):
                raise ValueError(f"bad slug {slug!r}")
        if bool(self.slugs) != (self.match is not None):
            raise ValueError(f"{self.nirfInstituteId}: slugs and match go together")
        if self.match == "parent" and not (self.matchNote or "").strip():
            raise ValueError(f"{self.nirfInstituteId}: a parent match needs matchNote")
        return self


class NirfRanking(BaseModel):
    model_config = ConfigDict(extra="forbid")

    year: int = Field(ge=2016)
    edition: str
    releasedOn: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    source: NirfSource
    releaseSource: ReleaseSource | None = None
    note: str
    count: int
    rankings: list[NirfRankRow]

    @model_validator(mode="after")
    def _consistent(self) -> "NirfRanking":
        if self.edition != f"India Rankings {self.year}: Management" or self.source.quote != self.edition:
            raise ValueError("edition and source quote must be the page heading 'India Rankings <year>: Management'")
        if str(self.year) not in self.source.url:
            raise ValueError("source url is not the page for this year")
        if self.count != len(self.rankings):
            raise ValueError("count does not match the number of rows")
        ids = [r.nirfInstituteId for r in self.rankings]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate NIRF institute id")
        ranks = [r.rank for r in self.rankings]
        if ranks != sorted(ranks):
            raise ValueError("rows must be in rank order")
        # Competition ranking: a tie at rank r shared by k rows means the next rank is r + k.
        for i, r in enumerate(ranks):
            if r != ranks.index(r) + 1:
                raise ValueError(f"rank {r} at position {i + 1} breaks competition ranking")
        for a, b in zip(self.rankings, self.rankings[1:]):
            if a.score < b.score:
                raise ValueError(f"score order broken between ranks {a.rank} and {b.rank}")
        slugs = [s for r in self.rankings for s in r.slugs]
        if len(slugs) != len(set(slugs)):
            raise ValueError("a slug is mapped to more than one ranked institute")
        return self


def known_slugs() -> set[str]:
    return {p.stem for d in SLUG_DIRS for p in (MBA_DIR / d).glob("*.json") if p.stem != "index"}


def load_rankings() -> dict[int, NirfRanking]:
    out: dict[int, NirfRanking] = {}
    for path in sorted(RANKINGS_DIR.glob("nirf-management-*.json")):
        ranking = NirfRanking.model_validate(json.loads(path.read_text(encoding="utf-8")))
        if path.stem != f"nirf-management-{ranking.year}":
            raise ValueError(f"{path.name}: year {ranking.year} does not match the file name")
        out[ranking.year] = ranking
    return out


def validate_all() -> list[str]:
    known = known_slugs()
    return [
        f"{year} rank {row.rank}: unknown slug {slug!r}"
        for year, ranking in load_rankings().items()
        for row in ranking.rankings
        for slug in row.slugs
        if slug not in known
    ]
