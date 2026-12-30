"""NIRF Management rankings (data/mba/rankings) and the IIM cut-off archive (data/mba/cutoff-archive)."""
import copy
import json

import pytest
from pydantic import ValidationError

from api.mba import cutoff_archive_models as ca
from api.mba import ranking_models as rk

RANKINGS = rk.load_rankings()
ARCHIVES = ca.load_archives()
IIM_SLUGS = {p.stem for p in ca.PROGRAMS_DIR.glob("iim-*.json")}


def raw_ranking(year: int) -> dict:
    return json.loads((rk.RANKINGS_DIR / f"nirf-management-{year}.json").read_text(encoding="utf-8"))


def raw_archive(slug: str) -> dict:
    return json.loads((ca.ARCHIVE_DIR / f"{slug}.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- NIRF rankings
def test_rankings_are_valid_and_slugs_exist():
    assert set(RANKINGS) == {2024, 2025}
    assert rk.validate_all() == []
    for ranking in RANKINGS.values():
        assert ranking.count == 100
        assert ranking.source.archiveUrl and ranking.source.quote == ranking.edition


def test_known_rows():
    r25 = {r.rank: r for r in RANKINGS[2025].rankings}
    assert (r25[1].name, r25[1].score, r25[1].slugs) == ("Indian Institute of Management Ahmedabad", 83.29, ["iim-ahmedabad"])
    assert r25[4].slugs == ["dms-iit-delhi"] and r25[4].match == "parent"
    assert [r.rank for r in RANKINGS[2025].rankings].count(46) == 2  # tie, no rank 47
    assert 47 not in r25


def test_every_iim_is_mapped_in_both_years():
    for ranking in RANKINGS.values():
        mapped = {s for r in ranking.rankings for s in r.slugs if s.startswith("iim-")}
        assert mapped == IIM_SLUGS


def test_2025_file_matches_the_older_nirf_snapshot():
    old = json.loads((rk.MBA_DIR / "nirf-management.json").read_text(encoding="utf-8"))
    new = {r.nirfInstituteId: r for r in RANKINGS[2025].rankings}
    for row in old["rankings"]:
        got = new[row["nirfInstituteId"]]
        assert (got.rank, got.score, got.city, got.state) == (row["rank"], row["score"], row["city"], row["state"])


def test_ranking_rejects_bad_data():
    base = raw_ranking(2025)
    bad = copy.deepcopy(base)
    bad["rankings"][0]["slugs"] = []  # match without slugs
    with pytest.raises(ValidationError):
        rk.NirfRanking.model_validate(bad)
    bad = copy.deepcopy(base)
    bad["rankings"][3]["matchNote"] = None  # parent match needs a note
    with pytest.raises(ValidationError):
        rk.NirfRanking.model_validate(bad)
    bad = copy.deepcopy(base)
    bad["source"]["url"] = "https://www.example.com/Rankings/2025/ManagementRanking.html"
    with pytest.raises(ValidationError):
        rk.NirfRanking.model_validate(bad)
    bad = copy.deepcopy(base)
    bad["rankings"][1]["rank"] = 3  # breaks competition ranking
    with pytest.raises(ValidationError):
        rk.NirfRanking.model_validate(bad)
    bad = copy.deepcopy(base)
    bad["rankings"][5]["slugs"] = ["iim-ahmedabad"]  # same slug on two rows
    with pytest.raises(ValidationError):
        rk.NirfRanking.model_validate(bad)


# ---------------------------------------------------------------- IIM cut-off archive
def test_archive_covers_every_iim_and_is_valid():
    assert set(ARCHIVES) == IIM_SLUGS
    assert ca.validate_all() == []


def test_found_batches_cite_official_sources_with_quotes():
    for archive in ARCHIVES.values():
        for batch in archive.batches:
            for src in ([batch.source] if batch.source else []) + batch.extraSources:
                assert ca.is_official_url(src.url) and src.quote
                assert "web.archive.org" not in src.url  # archive copies go in archiveUrl


def test_archive_does_not_contradict_latest_programs_data():
    """Where programs/<slug>.json holds 2026-28 rows, the archive's 2026-28 rows carry the same thresholds."""
    for slug, archive in ARCHIVES.items():
        prog = json.loads((ca.PROGRAMS_DIR / f"{slug}.json").read_text(encoding="utf-8"))
        latest = {
            (c.get("programCode"), c["category"], c["pwd"], c.get("gender"), c.get("minWorkExMonths")):
                (c.get("overall"), c.get("varc"), c.get("dilr"), c.get("qa"))
            for c in prog["cutoffs"] if c["policyBatch"] == "2026-28" and not c.get("noPercentileMinimum")
        }
        batch = next(b for b in archive.batches if b.batch == "2026-28")
        if not latest or batch.status != "found":
            continue
        for rec in batch.records:
            if rec.key() in latest:
                assert latest[rec.key()] == (rec.overall, rec.varc, rec.dilr, rec.qa), (slug, rec.key())


def test_known_archive_values():
    indore = {(r.category, r.pwd): r for r in next(b for b in ARCHIVES["iim-indore"].batches if b.batch == "2021-23").records}
    assert (indore[("General", False)].overall, indore[("General", False)].qa) == (90, 80)
    assert indore[("ST", False)].overall == 50
    iima = {(r.category, r.pwd): r for r in next(b for b in ARCHIVES["iim-ahmedabad"].batches if b.batch == "2023-25").records}
    assert (iima[("General", False)].overall, iima[("General", False)].varc) == (80, 70)


def test_archive_rejects_bad_data():
    base = raw_archive("iim-indore")
    bad = copy.deepcopy(base)
    bad["batches"] = bad["batches"][1:]  # a batch left out
    with pytest.raises(ValidationError):
        ca.CutoffArchive.model_validate(bad)
    bad = copy.deepcopy(base)
    bad["batches"][0]["source"]["url"] = "https://www.shiksha.com/some-cutoff-page"  # not official
    with pytest.raises(ValidationError):
        ca.CutoffArchive.model_validate(bad)
    bad = copy.deepcopy(base)
    bad["batches"][0]["source"]["archiveUrl"] = "https://web.archive.org/web/20210518141612/https://iimidr.ac.in/other.pdf"
    with pytest.raises(ValidationError):
        ca.CutoffArchive.model_validate(bad)
    bad = copy.deepcopy(base)
    bad["batches"][0]["status"] = "missing"  # missing with records and no reason
    with pytest.raises(ValidationError):
        ca.CutoffArchive.model_validate(bad)
    bad = copy.deepcopy(base)
    bad["batches"][0]["records"].append(copy.deepcopy(bad["batches"][0]["records"][0]))  # duplicate
    with pytest.raises(ValidationError):
        ca.CutoffArchive.model_validate(bad)
    bad = copy.deepcopy(base)
    bad["batches"][0]["catYear"] = 2021  # 2021-23 is CAT 2020
    with pytest.raises(ValidationError):
        ca.CutoffArchive.model_validate(bad)
    bad = copy.deepcopy(base)
    bad["batches"][0]["source"]["offlineSince"] = "30 Dec 2026"  # not YYYY-MM-DD
    with pytest.raises(ValidationError):
        ca.CutoffArchive.model_validate(bad)
    bad = copy.deepcopy(base)
    bad["batches"][0]["source"]["offlineSince"] = "2026-12-30"
    bad["batches"][0]["source"]["archiveUrl"] = None  # offline with nothing to link to
    with pytest.raises(ValidationError):
        ca.CutoffArchive.model_validate(bad)


def test_offline_sources_keep_an_archived_copy():
    offline = [b.source for a in ARCHIVES.values() for b in a.batches if b.source and b.source.offlineSince]
    assert offline  # IIMs move or delete old policy PDFs
    assert all(s.archiveUrl for s in offline)


def test_missing_batches_hold_no_values():
    missing = [(s, b.batch) for s, a in ARCHIVES.items() for b in a.batches if b.status == "missing"]
    assert missing  # some years are genuinely not published officially
    for slug, batch_name in missing:
        batch = next(b for b in ARCHIVES[slug].batches if b.batch == batch_name)
        assert not batch.records and batch.missingReason
