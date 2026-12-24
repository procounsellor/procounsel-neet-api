from __future__ import annotations

import pytest

from api import college_search as cs

ROWS = [
    [1, "Maharashtra", "Mumbai", "", "", "INDIAN INSTITUTE OF TECHNOLOGY, BOMBAY", "", "", "", ""],
    [2, "Delhi", "Delhi", "", "", "INDIAN INSTITUTE OF TECHNOLOGY, DELHI", "", "", "", ""],
    [3, "Maharashtra", "Pune", "State", "Savitribai Phule Pune University", "COEP (Shivajinagar)", "Affiliated College", "", "", ""],
]


@pytest.fixture
def seeded(api, db):
    cs.reset_for_tests()
    db.data["collegeDirectory"] = {"meta": {"shards": ["a", "b"], "count": 3},
                                   "a": {"rows": cs.pack_rows(ROWS[:2])}, "b": {"rows": cs.pack_rows(ROWS[2:])}}
    yield api
    cs.reset_for_tests()


def names(api, q, **params):
    reply = api.get("/api/v1/college-search", params={"q": q, **params})
    assert reply.status_code == 200, reply.text
    return [r["college_name"] for r in reply.json()["results"]]


def test_search(seeded):
    assert names(seeded, "iit bom") == ["INDIAN INSTITUTE OF TECHNOLOGY, BOMBAY"]
    assert names(seeded, "coep shiv") == ["COEP (Shivajinagar)"]
    assert len(names(seeded, "iit")) == 2 and len(names(seeded, "iit", limit=1)) == 1


@pytest.mark.parametrize("q", ["", "  ", '"', "*", "(", "&", "NEAR(", "a OR", "-", "zzzz"])
def test_odd_input_is_an_empty_list(seeded, q):
    assert names(seeded, q) == []


def test_shape_and_cache(seeded):
    reply = seeded.get("/api/v1/college-search?q=coep")
    assert reply.json()["results"] == [{
        "id": 3, "college_name": "COEP (Shivajinagar)", "university_name": "Savitribai Phule Pune University",
        "state": "Maharashtra", "district": "Pune", "college_type": "Affiliated College", "university_type": "State"}]
    assert "s-maxage" in reply.headers["cache-control"]
    assert seeded.get("/api/v1/college-search/health").json() == {"ok": True, "total_colleges": 3}


def test_missing_data_is_503_and_recovers(api, db):
    cs.reset_for_tests()
    assert api.get("/api/v1/college-search?q=iit").status_code == 503
    db.data["collegeDirectory"] = {"meta": {"shards": ["a"], "count": 2}, "a": {"rows": cs.pack_rows(ROWS[:2])}}
    assert len(names(api, "iit")) == 2
    cs.reset_for_tests()
