"""College-name autocomplete over the 71,642-row AISHE college list (was college-search-api + colleges.db).

Source of truth: Firestore ``collegeDirectory``. The list is stored as a few gzipped shards, not one document
per college: a search needs the whole list, and Firestore has no text search. Each instance reads the shards
once, builds the same in-memory SQLite FTS5 index the old service shipped as a file, and answers from memory,
so a keystroke never costs a database read. Seeded by ``scripts/college_search/import_colleges.py``.
"""

from __future__ import annotations

import gzip
import json
import re
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from api.db import SafeFirestore, get_db

COLLECTION = "collegeDirectory"
META_ID = "meta"
SHARD_TIMEOUT = 20
COLUMNS = ("id", "State", "District", "University_Type", "University_Name", "College_Name", "College_Type",
           "Address", "Website", "Management")
FTS_COLUMNS = ("College_Name", "University_Name", "College_Type", "State", "District", "Address", "Website",
               "Management")
CACHE = "public, max-age=300, s-maxage=86400, stale-while-revalidate=604800"

router = APIRouter(prefix="/api/v1/college-search", tags=["College search"])

# Shorthand students type -> the words the list uses.
ABBREVIATIONS = {
    "iit": "Indian Institute of Technology",
    "nit": "National Institute of Technology",
    "iim": "Indian Institute of Management",
    "iisc": "Indian Institute of Science",
    "iiit": "Indian Institute of Information Technology",
    "jnu": "Jawaharlal Nehru University",
    "dtu": "Delhi Technological University",
    "nsut": "Netaji Subhas University of Technology",
    "nsit": "Netaji Subhas University of Technology",
    "bits": "Birla Institute of Technology",
    "bit": "Birla Institute of Technology",
    "vit": "Vellore Institute of Technology",
    "au": "Anna University",
    "sppu": "Savitribai Phule Pune University",
    "du": "University of Delhi",
    "ipu": "Guru Gobind Singh Indraprastha University",
    "ggsipu": "Guru Gobind Singh Indraprastha University",
    "mu": "Mumbai University",
    "pu": "Panjab University",
    "rtu": "Rajasthan Technical University",
}


def fts_query(text: str) -> str:
    """'iit bom' -> every word must match, the last one as a prefix (live typing)."""
    expanded = " ".join(ABBREVIATIONS.get(w, w) for w in text.lower().split())
    words = [w for w in re.sub(r'["*^]', "", expanded).split() if re.search(r"\w", w)]
    return " ".join(f'"{w}"*' if i == len(words) - 1 else f'"{w}"' for i, w in enumerate(words))


def pack_rows(rows: list[tuple[Any, ...]]) -> bytes:
    return gzip.compress(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode(), mtime=0)


def unpack_rows(blob: bytes) -> list[list[Any]]:
    return json.loads(gzip.decompress(blob))


class CollegeIndex:
    def __init__(self, rows: list[Any]) -> None:
        self._lock = threading.Lock()
        self._db = sqlite3.connect(":memory:", check_same_thread=False)
        self._db.execute(f"CREATE TABLE colleges ({', '.join(['id INTEGER PRIMARY KEY', *(f'{c} TEXT' for c in COLUMNS[1:])])})")
        self._db.executemany(f"INSERT INTO colleges VALUES ({','.join('?' * len(COLUMNS))})", rows)
        self._db.execute(
            f"CREATE VIRTUAL TABLE fts USING fts5({', '.join(FTS_COLUMNS)}, content='colleges', content_rowid='id')")
        self._db.execute("INSERT INTO fts(fts) VALUES ('rebuild')")
        self.count = self._db.execute("SELECT COUNT(*) FROM colleges").fetchone()[0]

    def search(self, text: str, limit: int) -> list[dict[str, Any]]:
        match = fts_query(text)
        if not match:
            return []
        with self._lock:
            rows = self._db.execute(
                "SELECT c.id, c.College_Name, c.University_Name, c.State, c.District, c.College_Type, c.University_Type "
                "FROM fts JOIN colleges c ON c.id = fts.rowid WHERE fts MATCH ? ORDER BY fts.rank LIMIT ?",
                (match, limit)).fetchall()
        return [{"id": r[0], "college_name": r[1], "university_name": r[2], "state": r[3] or None,
                 "district": r[4] or None, "college_type": r[5] or None, "university_type": r[6] or None}
                for r in rows]


_index: CollegeIndex | None = None
_index_lock = threading.Lock()


def load_index(db: SafeFirestore) -> CollegeIndex:
    collection = db.collection(COLLECTION)
    meta = collection.document(META_ID).get(timeout=SHARD_TIMEOUT).to_dict()
    if not meta:
        raise RuntimeError("collegeDirectory is empty: run scripts/college_search/import_colleges.py")

    def read(shard_id: str) -> list[Any]:
        shard = collection.document(shard_id).get(timeout=SHARD_TIMEOUT).to_dict()
        if not shard:
            raise RuntimeError(f"collegeDirectory/{shard_id} is missing")
        return unpack_rows(shard["rows"])

    with ThreadPoolExecutor(6) as pool:
        rows = [row for shard in pool.map(read, meta["shards"]) for row in shard]
    if len(rows) != meta["count"]:
        raise RuntimeError(f"collegeDirectory has {len(rows)} rows, expected {meta['count']}")
    return CollegeIndex(rows)


def get_index(db: SafeFirestore = Depends(get_db)) -> CollegeIndex:
    global _index
    if _index is None:
        with _index_lock:
            if _index is None:
                try:
                    _index = load_index(db)
                except Exception as error:  # the browser gets a clean retryable answer, the log gets the reason
                    print(f"college search: index not loaded: {type(error).__name__}: {error}")
                    raise HTTPException(503, "College search is temporarily unavailable.") from error
    return _index


def reset_for_tests() -> None:
    global _index
    _index = None


@router.get("", summary="Colleges matching a typed name")
def search(
    response: Response,
    q: str = Query(default="", max_length=200),
    limit: int = Query(default=10, ge=1, le=50),
    index: CollegeIndex = Depends(get_index),
) -> dict[str, Any]:
    results = index.search(q, limit)
    response.headers["Cache-Control"] = CACHE
    return {"results": results}


@router.get("/health")
def health(index: CollegeIndex = Depends(get_index)) -> dict[str, Any]:
    return {"ok": True, "total_colleges": index.count}
