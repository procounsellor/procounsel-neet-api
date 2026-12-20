"""Re-verify official sources against the live documents.

For every official source in data/mba/programs/<slug>.json and
data/mba/composite/<slug>.json, fetch the document at its url and check that
its stored verbatim quotes still hold there: every number in the quotes must
appear in the document, and at least 90% of the quote words (tables are
transcribed cell by cell, so word order is not compared; editorial notes in
[brackets] are ignored).

Read-only by default: prints a report. With --apply, a source that passes gets
retrievedAt set to today, so the date a page shows as "checked" is the day it
was really checked. Exception: a composite file whose status is not
"published" is never re-dated, because there the date also says when the
IIM's site was last searched for a newer policy, which this script does not do. A source that fails is left alone and listed: its document
changed (a new batch's fees, a new placement report) and needs a person to
update the figures, not a new date.

Numbers are matched against the document with spaces and thousands separators
removed, so "27,50,000" and "2750000" or a figure split across PDF text runs
still match; words are also looked for with spaces removed, because some PDFs
extract as letter-spaced text. A PDF with no text layer (a scan) is reported as "no_text", never
as "changed": its figures can only be checked by reading the page image. The
same goes for a quote whose [note] says it was transcribed from a page image.
Google Drive share links are fetched through Drive's public download link,
because the share link itself returns a viewer page, not the document.

    python -I scripts/mba/reverify_sources.py [--apply] [--only iim-rohtak,...]
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import io
import json
import logging
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data" / "mba"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
WORD_SHARE = 0.90


def download_url(url: str) -> str:
    m = re.match(r"https://drive\.google\.com/file/d/([\w-]+)", url)
    return f"https://drive.google.com/uc?export=download&id={m.group(1)}" if m else url


def fetch_text(url: str) -> str:
    req = urllib.request.Request(download_url(url), headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310 (official https sources only)
        body = r.read()
    if body[:5] == b"%PDF-":
        logging.disable(logging.WARNING)
        from pypdf import PdfReader

        return "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(body)).pages)
    s = body.decode("utf8", "replace")
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", s)
    return html.unescape(re.sub(r"<[^>]+>", " ", s))


def numbers(s: str) -> list[str]:
    return [n.replace(",", "") for n in re.findall(r"\d[\d,]*(?:\.\d+)?", s)]


def words(s: str) -> list[str]:
    return [w.lower() for w in re.findall(r"[A-Za-z]{3,}", s)]


def official_sources(node, path=""):
    if isinstance(node, dict):
        if node.get("kind") == "official" and node.get("url"):
            yield path, node
        for k, v in node.items():
            yield from official_sources(v, f"{path}/{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from official_sources(v, f"{path}[{i}]")


def check(src: dict, cache: dict) -> tuple[str, str]:
    quotes = src.get("quotes") or ([src["quote"]] if src.get("quote") else [])
    if not quotes:
        return "no_quote", ""
    url = src["url"]
    if url not in cache:
        try:
            text = fetch_text(url)
            flat = re.sub(r"[\s,]", "", text)
            cache[url] = (set(words(text)), flat, len(text.strip()))
        except Exception as e:  # noqa: BLE001
            cache[url] = e
    doc = cache[url]
    if isinstance(doc, Exception):
        return "fetch_error", str(doc)[:80]
    if doc[2] < 50:
        return "no_text", "no text layer (scanned PDF?): check the page image by eye"
    q = re.sub(r"\[[^\]]*\]", " ", " ".join(quotes))
    miss_n = [n for n in numbers(q) if n not in doc[1]]
    qw = words(q)
    flat_lower = doc[1].lower()
    # Letter-spaced PDF text ("P L A C E M E N T") only matches once spaces are gone.
    miss_w = [w for w in qw if w not in doc[0] and w not in flat_lower]
    failed = ""
    if miss_n:
        failed = f"numbers not found: {', '.join(miss_n[:6])}"
    elif qw and len(miss_w) > (1 - WORD_SHARE) * len(qw):
        failed = f"{len(miss_w)}/{len(qw)} words not found"
    if failed and re.search(r"\[[^\]]*transcrib", " ".join(quotes), re.I):
        # The quote says its figures were read from a page image, so the text layer cannot confirm them.
        return "no_text", f"{failed}; quote was transcribed from a page image: check it by eye"
    if failed:
        return "changed", failed
    return "ok", ""


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="set retrievedAt to today on sources that pass")
    ap.add_argument("--only", default="", help="comma-separated slugs")
    args = ap.parse_args()
    only = {s for s in args.only.split(",") if s}
    today = dt.date.today().isoformat()
    cache: dict = {}
    totals: dict[str, int] = {}
    for folder in ("programs", "composite"):
        for f in sorted((DATA / folder).glob("*.json")):
            if only and f.stem not in only:
                continue
            data = json.loads(f.read_text(encoding="utf8"))
            redate = args.apply and not (folder == "composite" and data.get("status") != "published")
            changed = False
            for path, src in official_sources(data):
                status, why = check(src, cache)
                totals[status] = totals.get(status, 0) + 1
                if status != "ok":
                    print(f"{status:<11} {folder}/{f.stem}{path}  {why}  {src['url']}")
                elif redate and src.get("retrievedAt") != today:
                    src["retrievedAt"] = today
                    changed = True
            if changed:
                text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
                f.write_text(text, encoding="utf8", newline="\n")
    print("totals:", totals)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
