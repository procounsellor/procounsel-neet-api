"""Copy Neon ``referrer_logs`` (exported as JSON lines) into Firestore.

    python -m scripts.visits.import_neon --file referrer_logs.jsonl [--apply] [--after-id N]

Safe to repeat: visit ``id`` becomes document ``neon-{id}`` and each hour's Neon totals go to ``{hour}-neon``,
both overwritten with the same content. ``--after-id`` skips visits already copied, but the hourly totals are
always rebuilt from the whole file, so always export the full table.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from api.db import get_db
from api.visits import HOURS, VISITS, clean, combo_key, hour_id, hour_of, summarise

BATCH = 400


def convert(row: dict[str, Any]) -> tuple[int, dict[str, str], int]:
    visit = clean({"source": row["source"], "referrerUrl": row["referrer_url"], "landingPage": row["landing_page"],
                   "utmSource": row["utm_source"], "utmMedium": row["utm_medium"], "utmCampaign": row["utm_campaign"]})
    return int(row["id"]), visit, int(row["created_at"])


def hourly(visits: list[tuple[int, dict[str, str], int]]) -> dict[str, dict[str, Any]]:
    counts: dict[int, Counter[tuple[str, str]]] = defaultdict(Counter)
    for _, visit, at in visits:
        counts[hour_of(at)][combo_key(visit)] += 1
    return {f"{hour_id(h)}-neon": {"hour": h, "total": c.total(), "combos": {k: {"k": t, "n": n} for (k, t), n in c.items()}}
            for h, c in counts.items()}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", required=True)
    parser.add_argument("--after-id", type=int, default=0)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    with open(args.file, encoding="utf-8") as lines:
        visits = [convert(json.loads(line)) for line in lines]
    hours = hourly(visits)
    if sum(h["total"] for h in hours.values()) != len(visits):
        raise SystemExit("Hourly totals do not add up to the visits.")
    new = [v for v in visits if v[0] > args.after_id]
    print(f"{len(visits)} visits, {len(hours)} hours; {len(new)} visits to copy")
    if not args.apply:
        print("Dry run: nothing written.")
        return

    db = get_db()
    docs = [(VISITS, f"neon-{i}", {**visit, "createdAt": at}) for i, visit, at in new]
    docs += [(HOURS, doc_id, data) for doc_id, data in hours.items()]

    def write(chunk: list[tuple[str, str, dict[str, Any]]]) -> int:
        batch = db.batch()
        for collection, doc_id, data in chunk:
            batch.set(db.collection(collection).document(doc_id), data)
        batch.commit(timeout=60)
        return len(chunk)

    with ThreadPoolExecutor(6) as pool:
        written = sum(pool.map(write, [docs[i:i + BATCH] for i in range(0, len(docs), BATCH)]))
    print(f"{written} documents written")

    stored = {s.id: s.to_dict() for s in db.collection(HOURS).stream(timeout=120) if s.id.endswith("-neon")}
    if summarise(stored.values()) != summarise(hours.values()):
        raise SystemExit("MISMATCH: hourly totals in Firestore differ from the export")
    count = db.collection(VISITS).where("createdAt", "<=", max(v[2] for v in visits)).count().get(timeout=60)[0][0].value
    print(f"Read back: {sum(h['total'] for h in stored.values())} visits in {len(stored)} hours; "
          f"{count} visit documents up to the last exported time")


if __name__ == "__main__":
    main()
