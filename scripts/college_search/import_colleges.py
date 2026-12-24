"""Load colleges.db (college-search-api) into Firestore ``collegeDirectory``.

    python -m scripts.college_search.import_colleges --db ../college-search-api/colleges.db [--apply]

Writes new shard documents first and switches ``meta`` to them last, so a reader never sees half a list.
Without --apply it only reports. Reads everything back and compares after writing.
"""

from __future__ import annotations

import argparse
import hashlib
import sqlite3

from api.college_search import COLLECTION, COLUMNS, META_ID, SHARD_TIMEOUT, pack_rows, unpack_rows
from api.db import get_db

ROWS_PER_SHARD = 12_000
MAX_BYTES = 900_000  # Firestore's document limit is 1 MiB


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    source = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    rows = [list(r) for r in source.execute(f"SELECT {', '.join(COLUMNS)} FROM colleges ORDER BY id")]
    blobs = [pack_rows(rows[i:i + ROWS_PER_SHARD]) for i in range(0, len(rows), ROWS_PER_SHARD)]
    if max(map(len, blobs)) > MAX_BYTES:
        raise SystemExit(f"A shard is {max(map(len, blobs))} bytes; lower ROWS_PER_SHARD.")
    version = hashlib.sha256(b"".join(blobs)).hexdigest()[:10]
    ids = [f"{version}-{i}" for i in range(len(blobs))]
    print(f"{len(rows)} colleges -> {len(blobs)} shards, sizes {[len(b) for b in blobs]}, version {version}")
    if not args.apply:
        print("Dry run: nothing written.")
        return

    collection = get_db().collection(COLLECTION)
    for shard_id, blob in zip(ids, blobs):
        collection.document(shard_id).set({"rows": blob}, timeout=60)
    collection.document(META_ID).set({"version": version, "shards": ids, "count": len(rows)}, timeout=30)

    stored: list[list[object]] = []
    for shard_id in collection.document(META_ID).get(timeout=30).to_dict()["shards"]:
        stored.extend(unpack_rows(collection.document(shard_id).get(timeout=SHARD_TIMEOUT).to_dict()["rows"]))
    if stored != rows:
        raise SystemExit("MISMATCH: Firestore does not match colleges.db")
    print(f"Written and read back: {len(stored)} colleges, identical.")


if __name__ == "__main__":
    main()
