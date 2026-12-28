# Procounsel NEET API Reference

Base URL for local development:

```text
http://127.0.0.1:8000
```

Run locally:

```bash
pip install -r requirements.txt
uvicorn api.main:app --reload --host 127.0.0.1 --port 8000
```

Interactive docs:

```text
http://127.0.0.1:8000/docs
```

## Health

```http
GET /health
```

Returns API status and loaded data counts.

## States

```http
GET /api/v1/states
```

Returns all states that have imported college records.

## Colleges

```http
GET /api/v1/colleges?state=Maharashtra&college_type=Private&q=dhule&limit=20&offset=0
```

Query params:

- `state`: state name or `All India`
- `college_type`: `All types`, `Government`, `Private`, `Deemed`
- `q`: optional college/city search
- `limit`: 1 to 500
- `offset`: pagination offset

College response rows include cutoff year metadata:

```json
{
  "rounds": {
    "R1": 273017,
    "R2": 300369
  },
  "round_years": {
    "R1": 2025,
    "R2": 2025
  },
  "round_sources": {
    "R1": "official_state_cutoff",
    "R2": "directory_reference"
  },
  "year_wise_rounds": {
    "2025": {
      "R1": {
        "closing_rank": 38404,
        "source": "official_state_cutoff",
        "source_label": "State Common Entrance Test Cell, Maharashtra",
        "verified": true
      },
      "R2": {
        "closing_rank": 41052,
        "source": "directory_reference",
        "source_label": "Directory reference",
        "verified": false
      }
    }
  },
  "cutoff_year": 2025,
  "official_cutoffs": []
}
```

For directory rows without an explicit source year, the API marks imported cutoff ranks as `2025` because the current directory cutoff dataset is 2025-based. Official MCC/state cutoff rows use the exact normalized source year. New frontend work should prefer `year_wise_rounds`; older fields `rounds`, `round_years`, and `round_sources` remain for backward compatibility. When official state rows match a directory college, `round_sources` shows which rounds came from `official_state_cutoff` versus `directory_reference`, and `official_cutoffs` contains the parsed source rows.

## Score To Estimated AIR

```http
GET /api/v1/score-rank?score=610
```

Returns approximate AIR from imported score-rank anchors. This is an estimate, not an official NTA rank.

## Fee Benefits

```http
GET /api/v1/fee-benefits?state=Maharashtra&gender=Female&category=General&counselling=State%20quota
```

Returns state/gender fee benefit guidance and source notes where imported.

## MCC Cutoff PDF Import

The 1272-page MCC PDF should not be parsed on every frontend request. Import it once into normalized JSON, then serve it through the API.

Windows PowerShell:

```powershell
python -m api.mcc_import `
  --pdf "D:\path\to\mcc-final-result.pdf" `
  --year 2026 `
  --round R1 `
  --source-url "https://mcc.nic.in/..." `
  --out data/official/normalized/mcc-cutoffs.json
```

Mac/Linux shell:

```bash
python -m api.mcc_import \
  --pdf "/path/to/mcc-final-result.pdf" \
  --year 2026 \
  --round R1 \
  --source-url "https://mcc.nic.in/..." \
  --out data/official/normalized/mcc-cutoffs.json \
  --merge
```

Always pass `--merge` when adding a round to the shared file: it replaces only that `year` + `round` and keeps every other year and round. Without it the file is overwritten with the one PDF.

The importer reads both MCC result layouts:

- Round 1 and stray rounds: one row per allotment (`SNo, Rank[, Roll No], Quota, Institute, Course, Allotted Category, Candidate Category, Remarks`).
- Round 2 onwards: one row per candidate with every earlier round's seat followed by this round's seat. Only candidates with a seat in this round's columns (fresh allotment, upgraded, retained) count towards that round's opening/closing rank; candidates who kept an earlier seat without opting for upgradation are not counted again.

PwD seats get their own category (`OPEN PwD`, `OBC PwD`, `EWS PwD`, `SC PwD`, `ST PwD`), so they no longer inflate the `OPEN`/`OBC`/... closing ranks.

Loaded data (NEET UG 2026, MCC final allotment results from mcc.nic.in → UG Medical → Current Events):

| Round label | MCC result | Cut-off groups |
|---|---|---|
| `R1` | Final Allotment Result for Round 1 (24-08-2026) | 3363 |
| `R2` | Final Result UG Round 2 (12-09-2026) | 3164 |
| `R3` | Final Allotment result for UG Round 3 (01-10-2026) | 2953 |
| `Stray` | Final Allotment Result for the Stray Vacancy Round (20-10-2026) | 1167 |
| `Special Stray` | Special stray vacancy round for MBBS + Round 5 BDS/B.Sc Nursing (06-11-2026) | 214 |
| `R6` | Final Allotment Result for UG Round 6, BDS/B.Sc Nursing only (20-11-2026) | 62 |

Each normalized cutoff row keeps `authority`, `year`, `round`, `quota`, `category`, `course`, `collegeName`, `openingRank`, `closingRank`, `sourceUrl`, `sourceFile`, `sourcePages`, `contentHash`, and `verificationStatus`.

## MCC Metadata

```http
GET /api/v1/mcc/metadata
```

Returns whether MCC cutoffs are loaded, generated timestamp, row counts, years, rounds, quotas, categories, courses, and source file path.

## State Cutoff PDF Import

Official state allotment PDFs are imported once into normalized JSON (`data/official/normalized/state-cutoffs.json`). Maharashtra CET Cell "Provisional Selection List only for MBBS/BDS courses" PDFs are supported (CAP rounds and stray vacancy rounds share one fixed-width layout):

```bash
python -m api.state_cutoff_import \
  --state maharashtra \
  --pdf "/path/to/mh-neet-ug-2026-mbbs-bds-cap-round-1.pdf" \
  --year 2026 \
  --round R1 \
  --source-url "https://statecetcell.s3.ap-south-1.amazonaws.com/2026/UG26/Sell_R1-mbbs.pdf" \
  --merge
```

Always pass `--merge` when adding a round to the shared file: it replaces only that `state` + `year` + `round` and keeps everything else (re-running the same command is idempotent). Without it the file is overwritten with the one PDF. The importer refuses to write when a PDF yields no allotment rows.

How rows are counted (parser `maharashtra-cap-pdf-v2`, used for every 2026 round):

- `category` is the category of the allotted **seat**, not the candidate's own category: an OBC candidate on an `OPEN (EMD)` seat counts towards `OPEN`; `EMOBC (EMR)` counts towards `OBC`.
- Special seats get their own categories so they never inflate the open/social closing ranks: `PWD-OPEN`, `PWD-OBC`, `PWD-SC`, ... (PwD), `HA-OPEN`, `HA-OBC`, ... (hilly area), `DEF1`/`DEF2`/`DEF3` (defence), `ORP-A`/`ORP-C` (orphan), `MKB`, `IQ` (institute quota), `MINORITY` (minority-quota seats in minority colleges), `NRI`, and `AIQ` (private-university all-India-quota seats allotted in the state CAP; `counsellingType` is `Private university AIQ (state CAP)` for these, `State quota` for everything else).
- Women-reserved seats keep the same `category` with `quota` = `"<category> (W)"`, e.g. `OPEN (W)`; general seats have `quota` = `category`.
- `course` comes from the college code: `1xxx` = `MBBS`, `2xxx` = `BDS` (dental).
- Round 2 onwards: rows marked `(Ret.)`, `(No Pref)` or `(No Change)` hold an earlier round's seat and are not counted again; only seats allotted in that round set its opening/closing rank (`--include-carry-over` counts them too).
- "Choice Not Available" and "Disqualified-Joined by MCC" rows are skipped.

The 2025 R1 rows (parser `maharashtra-cap-pdf-v1`) predate these rules: their `category` is the candidate's category, `quota` is the raw PDF text (e.g. `OBC OPEN (EMD)`, `PWD PWD-OPEN PH`), PwD/institute-quota seats of open candidates are counted as `OPEN`, and every row is labelled `MBBS` (dental colleges included). Each row's `parserVersion` says which rules apply. For like-for-like 2025 vs 2026 open-seat comparisons use 2025 rows with `quota == "OPEN"`.

Loaded data:

| Year | Round label | Source (CET Cell NEET-UG 2026 portal, medical2026.mahacet.org/NEET-UG-2026) | Seats counted | Cut-off groups |
|---|---|---|---|---|
| 2025 | `R1` | DMER Maharashtra CAP Round 1 selection list | 10724 | 3677 |
| 2026 | `R1` | CAP Round 1 (31-08-2026) `Sell_R1-mbbs.pdf` | 10509 | 2156 |
| 2026 | `R2` | CAP Round 2 (12-09-2026) `SelectionList_R2-Web.pdf` | 4646 | 1246 |
| 2026 | `R3` | CAP Round 3 (11-10-2026) `MBBS_SelList+R3.pdf` | 4187 | 1250 |
| 2026 | `SVR1` | Online Stray Vacancy Round 1 (20-10-2026) `SelectionList R4.pdf` | 924 | 310 |
| 2026 | `SVR2` | Online Stray Vacancy Round 2 `SelectionList R5-Web.pdf` | 367 | 144 |
| 2026 | `SVR3` | Online Stray Vacancy Round 3 (25-10-2026) `MBBS R6-SVR3.pdf` | 223 | 85 |
| 2026 | `SSVR1` | Online Special Stray Vacancy Round 1 (08-11-2026) `SelectionList R7-Web - Only Selection R7.pdf` | 127 | 62 |
| 2026 | `SSVR2` | Online Special Stray Vacancy Round 2 `SelectionList R8-Web - Only Selection R8.pdf` | 72 | 40 |
| 2026 | `SSVR3` | Online Special Stray Vacancy Round 3 `SelectionList R9-Web - Only Selection R9.pdf` | 97 | 45 |
| 2026 | `SSVR4` | BDS-only Special Stray Vacancy Round 4 (21-11-2026) `BDS_SSVR4_.pdf` | 18 | 11 |
| 2026 | `SSVR5` | BDS-only Special Stray Vacancy Round 5 (26-11-2026) `Sell_listBDS_SVR2.pdf` | 14 | 11 |

Each normalized record keeps `exam`, `year`, `authority`, `state`, `counsellingType`, `round`, `quota`, `collegeCode`, `collegeName`, `course`, `category`, `openingRank`, `closingRank`, `allottedRows`, `sourceUrl`, `sourceFile`, `sourcePages`, `contentHash`, `parserVersion`, and `verificationStatus`.

## State Cutoff Metadata

```http
GET /api/v1/state-cutoffs/metadata
```

Auth: none. Returns whether official state cutoffs are loaded, generated timestamp, row counts, and the distinct states, years, rounds, categories and courses, plus the source path:

```json
{
  "loaded": true,
  "generated_at": "2026-12-13T10:53:06.987308+00:00",
  "raw_rows": 31908,
  "cutoff_groups": 9037,
  "states": ["Maharashtra"],
  "years": [2025, 2026],
  "rounds": ["R1", "R2", "R3", "SSVR1", "SSVR2", "SSVR3", "SSVR4", "SSVR5", "SVR1", "SVR2", "SVR3"],
  "categories": ["AIQ", "DEF1", "DEF2", "DEF3", "EWS", "HA-OBC", "HA-OPEN", "IQ", "MINORITY", "NTB", "NTC", "NTD", "OBC", "OPEN", "PWD-OBC", "PWD-OPEN", "SC", "SEBC", "ST", "VJA", "..."],
  "courses": ["BDS", "MBBS"],
  "source": "data/official/normalized/state-cutoffs.json"
}
```

## State Cutoffs

```http
GET /api/v1/state-cutoffs?state=Maharashtra&year=2026&round=R1&category=OPEN&course=MBBS&max_closing_rank=130000&limit=20
```

Auth: none. Query params (all optional):

- `state`: state name, case-insensitive (`Maharashtra`)
- `year`: counselling year (`2025`, `2026`)
- `round`: round label, case-insensitive (`R1`, `R2`, `R3`, `SVR1`..`SVR3`, `SSVR1`..`SSVR5`)
- `category`: seat category, exact match after upper-casing; `General`, `GEN` and `UR` map to `OPEN`. Use `PWD-OPEN`, `HA-OPEN`, `IQ`, ... for special seats (see metadata `categories`)
- `course`: `MBBS` or `BDS`
- `college_name`: partial college name search
- `max_closing_rank`: only rows with `closingRank` at or below this (>= 1)
- `limit`: 1 to 500 (default 50)
- `offset`: pagination offset (default 0)

Response (`items` are normalized records in file order: state, year, round, college name, category, closing rank):

```json
{
  "total": 2,
  "limit": 50,
  "offset": 0,
  "items": [
    {
      "exam": "NEET-UG",
      "year": 2026,
      "authority": "State Common Entrance Test Cell, Maharashtra",
      "state": "Maharashtra",
      "counsellingType": "State quota",
      "round": "R1",
      "quota": "OPEN",
      "collegeCode": "1101",
      "collegeName": "GMC MUMBAI",
      "course": "MBBS",
      "category": "OPEN",
      "openingRank": 1431,
      "closingRank": 6376,
      "allottedRows": 35,
      "sourceUrl": "https://statecetcell.s3.ap-south-1.amazonaws.com/2026/UG26/Sell_R1-mbbs.pdf",
      "sourceFile": "mh-neet-ug-2026-mbbs-bds-cap-round-1.pdf",
      "sourcePages": [2, 3, 4, 5, 6, 7, 8, 9, 10],
      "contentHash": "89794744cc5e39884798c79322c6329c4431641e3375dda0b0a0e1d90f684ec0",
      "parserVersion": "maharashtra-cap-pdf-v2",
      "verificationStatus": "parsed_from_official_state_pdf"
    }
  ],
  "source": "data/official/normalized/state-cutoffs.json"
}
```

Errors: `422` when a query param has the wrong type or is out of range (e.g. `limit=0`, `year=abc`). An unknown state/round/category returns `200` with `total: 0`.

Directory colleges (`/api/v1/colleges`, `/api/v1/predict`) that match an official state row by name take that row's `OPEN`/`OPEN` closing rank per round label; when two years share a label (2025 `R1`, 2026 `R1`) the latest year is used. All matched rows, every year, stay in `official_cutoffs`.

## MHT-CET

MHT-CET engineering prediction endpoints are available under `/api/v1/mht-cet`.

Health:

```http
GET /api/v1/mht-cet/health
```

Predict by rank:

```http
GET /api/v1/mht-cet/predict?rank=5000&category=OPEN&branch=Computer&top_n=15
```

Predict by percentile:

```http
GET /api/v1/mht-cet/predict/by-percentile?percentile=97.5&category=OBC&branch=IT&top_n=15
```

Predict by marks:

```http
GET /api/v1/mht-cet/predict/by-marks?marks=150&category=OPEN&branch=Mechanical&top_n=15
```

Convert marks or percentile to estimated rank:

```http
GET /api/v1/mht-cet/convert?marks=150
GET /api/v1/mht-cet/convert?percentile=97.5
```

Reference lists:

```http
GET /api/v1/mht-cet/categories
GET /api/v1/mht-cet/branches?category=OPEN
GET /api/v1/mht-cet/colleges?q=pune&branch=computer&category=OPEN&limit=20
```

Prediction rows include `college`, `best_branch`, `branches`, `best_closing_rank`, `best_closing_percentile`, and `chance`.

## JEE Main

JEE Main rank and JoSAA college prediction (NITs incl. IIEST Shibpur, IIITs, GFTIs)
under `/api/v1/jee-main`. Request bodies the chatbot backend's `/jee-main/*` accepted
still work (the website keeps that service as a backup); responses only add fields.
IITs are not included (they admit on JEE Advanced rank). Read-only, no auth.

```http
GET  /api/v1/jee-main/health
GET  /api/v1/jee-main/states
POST /api/v1/jee-main/predict-rank
POST /api/v1/jee-main/predict-colleges
```

### GET /health

`{ "status": "ok", "rows_loaded": 28242, "source": "data/reference/jee-main/josaa_orcr.csv",
"year": 2026, "round": 5, "rounds": { "2025": [6], "2026": [1, 5] } }`

### GET /states

The values `home_state` accepts (36 states and UTs, JoSAA names):
`{ "states": ["Andaman and Nicobar Islands", "Andhra Pradesh", ..., "West Bengal"] }`.
Matching is case-insensitive and ignores punctuation (`tamil nadu`, `Jammu & Kashmir`
work); `Orissa`, `Pondicherry`, `NCT of Delhi`, `New Delhi`, `Uttaranchal`, `Daman and Diu`,
`Dadra and Nagar Haveli` and `J&K` are accepted as aliases.

### POST /predict-rank

Body: `{ "marks": 0-300, "shift_level": "easy" | "moderate" | "difficult" | "very_difficult" }`
(default `moderate`). Marks are rounded to a whole mark and looked up in the published
2026 and 2025 marks-vs-percentile rows (the same rows as the website's
`src/content/jeeMarksVsPercentile.ts`); the percentile range is the union of both years,
and rank ≈ (100 − percentile) / 100 × 13,04,653 (2026 Session 1 candidates).
`rank_range` = `[rank at the top percentile, rank at the bottom percentile]`;
`estimated_rank` is the middle of it for `moderate`, nearer the better end for
`difficult` (35%) / `very_difficult` (20%) and nearer the worse end for `easy` (65%).

```json
{ "marks": 200, "shift_level": "moderate", "percentile_range": [99.5731, 99.7825],
  "estimated_rank": 4203, "rank_range": [2838, 5568], "confidence": "High" }
```

`confidence` is `High` from 120 marks, else `Medium`. Errors: marks outside 0-300 → 422;
unknown `shift_level` → 400.

### POST /predict-colleges

Body (exactly one of `marks` / `percentile`):

| field | type | default | notes |
|---|---|---|---|
| `marks` | number 0-300 | – | converted with `/predict-rank` (uses `shift_level`) |
| `percentile` | number 0-100 | – | rank = (100 − p) / 100 × 13,04,653 |
| `shift_level` | string | `moderate` | only with `marks` |
| `category` | string | required | `GEN`, `OBC-NCL`, `GEN-EWS`, `SC`, `ST`; also `General`, `OPEN`, `OBC`, `EWS`. PwD: add ` (PwD)` or `-PwD` (e.g. `OBC-NCL (PwD)`) |
| `quota` | string | `OS` behaviour | `OS`, `HS`, `AI` (also `All India`, `Home State`, `GO`, `JK`, `LA`). Ignored when `home_state` is set |
| `pool` | string | `Gender-Neutral` | `Gender-Neutral` or `Female-Only` (female candidates get both pools) |
| `home_state` | string | null | one of `GET /states`. NEW |
| `category_rank` | int ≥ 1 | null | category (or PwD) rank; compared with category seats' closing ranks. Without it the CRL is used for every seat (conservative). NEW |
| `institute_types` | `["NIT","IIIT","GFTI"]` subset | all | NEW |
| `year`, `round` | int | latest year, its last round | NEW |
| `top_n` | int 1-50 | 30 | NEW (was a fixed 10) |

Quota rules: AI seats (all IIITs, most GFTIs) are open to everyone. With `home_state`,
HS seats are returned only at institutes whose HS quota covers that state and OS seats
everywhere else (JoSAA rule). Special cases: Goa candidates get the GO quota at NIT Goa;
Jammu and Kashmir / Ladakh candidates get JK / LA at NIT Srinagar; NIT Goa's HS quota
covers Dadra and Nagar Haveli and Daman and Diu and Lakshadweep; NIT Puducherry's HS
covers Puducherry and Andaman and Nicobar Islands. Without `home_state`: `HS` (or GO/JK/LA)
returns those seats wherever they exist; anything else returns OS seats.
OPEN seats are open to every category; a category candidate also gets their own seats.

Each institute is listed once with its best chance label; `closing_rank`, `seat_type`,
`quota` and `gender` come from the hardest seat row that earned that label, and
`program_name` lists every programme with that label. `chance`: `High` if the closing
rank is at or above (numerically ≥) the candidate's rank, `Medium` if it is up to 1,000
better than it; rows further away are dropped, so `Low` stays in the enum but is not
produced today (unchanged rule). Order: best chance first, then closest closing rank.

```json
{
  "estimated_rank": 12000, "year": 2026, "round": 5, "home_state": "Tamil Nadu",
  "colleges": [
    { "institute": "National Institute of Technology, Tiruchirappalli",
      "institute_short": "NIT Tiruchirappalli", "institute_type": "NIT", "state": "Tamil Nadu",
      "program_name": ["Civil Engineering (4 Years, Bachelor of Technology)", "..."],
      "closing_rank": 12200, "seat_type": "OPEN", "quota": "HS", "gender": "Gender-Neutral",
      "chance": "High" }
  ]
}
```

Errors: neither or both of marks/percentile, `top_n` outside 1-50, `institute_types`
other than NIT/IIIT/GFTI → 422; unknown `category`, `quota`, `pool`, `home_state`,
`year` or `round`, unknown `shift_level` → 400 (`detail` says which).

Data: `data/reference/jee-main/josaa_orcr.csv`, scraped from the official JoSAA
opening/closing ranks pages (josaa.admissions.nic.in: `CurrentORCR.aspx` for 2026,
`OpeningClosingRankArchieve.aspx` for 2025), NIT, IIIT and GFTI rows only. Columns:
`year, round, institute_type, institute, institute_short, state, home_states,
program_name, quota, seat_type, gender, opening_rank, closing_rank`. Rows whose rank has
the preparatory-list `P` suffix are left out. OPEN ranks are CRL; category ranks are
category ranks; PwD ranks are PwD ranks within the category.

## MCC Cutoffs

```http
GET /api/v1/mcc/cutoffs?year=2026&round=R1&course=MBBS&category=OPEN&quota=AIQ&college_name=AIIMS&max_closing_rank=5000&limit=20&offset=0
```

Query params:

- `year`: optional counselling year
- `round`: optional round label: `R1`, `R2`, `R3`, `Stray`, `Special Stray`, `R6` (case-insensitive; see `/api/v1/mcc/metadata` for the loaded list)
- `quota`: optional quota, such as `AIQ`, `Open Seat Quota` (AIIMS/JIPMER), `Self-Financed Merit Seat` (deemed), `DELHI UNIVERSITY QUOTA`
- `category`: optional category: `OPEN`, `OBC`, `SC`, `ST`, `EWS`, or the PwD variants `OPEN PwD`, `OBC PwD`, `SC PwD`, `ST PwD`, `EWS PwD`
- `course`: optional course, such as `MBBS`, `BDS`
- `college_name`: optional partial college name search
- `max_closing_rank`: optional rank ceiling
- `limit`: 1 to 500
- `offset`: pagination offset

Response shape:

```json
{
  "total": 1,
  "limit": 20,
  "offset": 0,
  "items": [
    {
      "authority": "MCC",
      "year": 2026,
      "round": "R1",
      "quota": "AIQ",
      "category": "OPEN",
      "course": "MBBS",
      "collegeName": "Example Medical College",
      "openingRank": 1200,
      "closingRank": 3500,
      "allottedRows": 12,
      "sourceUrl": "https://mcc.nic.in/...",
      "sourceFile": "mcc-final-result.pdf",
      "sourcePages": [12, 13],
      "contentHash": "sha256...",
      "verificationStatus": "parsed_from_official_pdf"
    }
  ],
  "source": "data/official/normalized/mcc-cutoffs.json"
}
```

Auth: none (public). Errors: `422` for invalid query params (e.g. `limit` > 500, non-integer `year`). Unknown filter values return `200` with `total: 0`.

Real example: `GET /api/v1/mcc/cutoffs?year=2026&round=R2&course=MBBS&quota=AIQ&category=OPEN&college_name=King%20George` returns one item, `King George Medical University, Lucknow`, `openingRank` 1088, `closingRank` 1687.

## Predictor

```http
POST /api/v1/predict
Content-Type: application/json
```

Example with AIR:

```json
{
  "neet_air": 111000,
  "domicile": "Maharashtra",
  "category": "General",
  "gender": "Female",
  "budget": "60L",
  "counselling": "State quota",
  "target_type": "Private",
  "limit": 10
}
```

Example with score only:

```json
{
  "neet_score": 484,
  "domicile": "Maharashtra",
  "category": "General",
  "gender": "Female",
  "budget": "60L",
  "counselling": "State quota",
  "target_type": "All types",
  "limit": 10
}
```

Response includes:

- `rank_used`
- `rank_label`
- `budget_rupees`
- `official_state_cutoff_pool`
- `ranked_pool`
- `unranked_pool`
- `excluded_by_budget`
- `category_warning`
- `items`

## Target College Check

```http
POST /api/v1/target-college-check
Content-Type: application/json
```

Example:

```json
{
  "college_name": "ACPM Medical College",
  "target_state": "Maharashtra",
  "neet_air": 111000,
  "domicile": "Maharashtra",
  "category": "General",
  "gender": "Female",
  "budget": "60L",
  "counselling": "State quota",
  "target_type": "Private"
}
```

Returns whether the college matched and a verdict such as `High chance`, `Good chance`, `Borderline`, `Low chance`, `Verify`, or `Need score/rank`.

## Important Data Warning

The API uses imported reference data from `data/reference/*.json`. College names, cutoffs, fee tracks, source notes, and benefits must be verified with MCC, state counselling authorities, official fee orders, and college notices before final choice filling.

## MBA (CAT prep)

Base path `/api/v1/mba`. The full contract (request/response schemas, errors) is
[`docs/mba-api.md`](mba-api.md); content import is in [`docs/mba-content-format.md`](mba-content-format.md).

- Public: `GET /exams`, `GET /exams/{examId}`, `GET /papers?examId=cat`, `GET /programs?state=&q=`,
  `GET /programs/{slug}`, `POST /eligibility` (Phase D: official minimum CAT thresholds, not closing cut-offs)
- Student (`Authorization: Bearer <jwtToken>`, role `mbaStudent`): `GET|PUT /me/profile`,
  `GET /me/dashboard`, `GET /questions`, `POST /practice/answers`, `PUT|DELETE /me/bookmarks/{questionId}`,
  `GET /me/mistakes`, `PATCH /me/mistakes/{questionId}`, `GET /daily`, `GET /tests`, `POST /attempts`,
  `GET /attempts/{id}`, `PATCH /attempts/{id}/responses`, `POST /attempts/{id}/sections/{sectionId}/submit`,
  `POST /attempts/{id}/submit`, `GET /attempts/{id}/result`, `GET /me/attempts`, `POST /ai/hint`,
  `GET /me/shortlist`, `GET|PUT|DELETE /me/shortlist/{slug}`
- Admin content review (`Authorization: Bearer <jwtToken>` from the Admin panel's
  `/api/auth/adminSignin`; caller must be in `admins` with a role in `MBA_CONTENT_ADMIN_ROLES`):
  `GET /admin/papers`, `GET /admin/papers/{paperId}/questions`, `PATCH /admin/questions/{id}`,
  `PATCH /admin/sets/{id}`, `POST /admin/questions/{id}/review`, `POST /admin/papers/{paperId}/publish`,
  `POST /admin/papers/{paperId}/unpublish`

Environment: `OPENAI_API_KEY` (AI tutor; 503 without it), `OPENAI_MODEL` (default `gpt-4o-mini`),
`MBA_AI_DAILY_LIMIT` (default 30), `MBA_BANK_TTL_SECONDS` (content cache, default 300),
`MBA_CONTENT_ADMIN_ROLES` (admin roles allowed to review content, default `superAdmin,COURSE`; `*` = any admin).

## Abroad universities

Base path `/api/v1/abroad`. Data lives in the `abroadUniversities` collection (doc id = slug), seeded from the
website's university list by `scripts/abroad/seed_universities.py` with facts and openly licensed campus photos
from Wikidata / Wikipedia / Wikimedia Commons (`scripts/abroad/collect_images.py`), then edited by admins.
Countries: `usa`, `uk`, `australia`, `ireland`.

Public (edge-cached, `s-maxage=300`; only `active` universities in a known country):

```http
GET /api/v1/abroad/universities?country=uk&q=london&level=Postgraduate&route=direct&sort=featured&limit=24&cursor=
GET /api/v1/abroad/universities/{slug}?country=uk
GET /api/v1/abroad/countries
```

- List: `{items: UniversitySummary[], total, nextCursor}` (admin list items also carry `active`). `sort=featured` (default) puts ranked universities
  first (best rank first), then those with a cover photo, then by name; `sort=name` is alphabetical. `q` matches
  every word against name, city and campuses. Pass `nextCursor` back as `cursor` for the next page.
- Summary: `slug, seedSlug, name, country, countryName, city, campuses[], levels[], routeTypes[], ranking,
  coverImage, logoUrl`. Detail adds `routes[], description, descriptionSource, website, founded,
  tuitionUsdApprox, gallery[] (≤8), logo, dataSources[], updatedAt`.
- `{slug}` also accepts the website's own slug (`seedSlug`); if that slug exists in two countries the answer is
  `409` until `?country=` is given. Unknown or hidden: `404`.
- Image: `url, thumbUrl, source (wikimedia|upload|other), credit, license, licenseUrl, sourceUrl, caption,
  width, height`. **Show `credit` + `license` (linked to `sourceUrl`) under every image whose source is not
  `upload`** - that is the licence condition for Wikimedia photos. Text from Wikipedia comes with
  `descriptionSource` (CC BY-SA 4.0), which must be credited the same way.

Admin (`Authorization: Bearer <jwtToken>` from the Admin panel; caller's `admins` role must be in
`ABROAD_ADMIN_ROLES`, default `superAdmin`, `*` = any admin; responses are `no-store`):

```http
GET    /api/v1/abroad/admin/universities?active=all|active|inactive&country=&q=&sort=name&limit=50&cursor=
GET    /api/v1/abroad/admin/universities/{slug}
PUT    /api/v1/abroad/admin/universities/{slug}
DELETE /api/v1/abroad/admin/universities/{slug}?hard=false
POST   /api/v1/abroad/admin/universities/{slug}/images   (multipart)
```

- `PUT` changes only the fields sent (`null` clears an optional one); unknown stored fields are kept. Creating a
  new slug needs `name` + `country` (`201`). Editable: `name, country, campuses, levels, routes, city,
  description, descriptionSource, website, founded, ranking, tuitionUsdApprox, coverImage, gallery, logo,
  active, dataSources`. Every changed field is added to `adminEdited`, and a re-seed never overwrites those.
  Third-party images without `credit`, `license` and `sourceUrl` are refused (`422`); image URLs must be https.
- `DELETE` hides the university (`active: false`); `?hard=true` removes the document and its uploaded images.
- Image upload: form fields `file` (JPEG/PNG/WebP by content, ≤3 MB), `kind` (`cover|gallery|logo`), optional
  `source, credit, license, licenseUrl, sourceUrl, caption`, and `attach=true` to set it as the cover/logo or
  append it to the gallery (`409` when the gallery already has 8). Stored publicly in the Java media bucket at
  `abroad/universities/{slug}/{uuid}.{ext}`. Errors: `400` empty, `413` too big, `415` not an image, `503`
  storage not configured.

Environment: `ABROAD_ADMIN_ROLES`, `ABROAD_CACHE_SECONDS` (per-instance cache of the collection, default 300),
`ABROAD_MEDIA_BUCKET` (defaults to `BUCKET_NAME`).

## Exam college predictors

Base path `/api/v1/exam-predictors`. One predictor per file in `data/reference/exam-cutoffs/` (format in its README);
adding a file adds the exam. Cut-offs come only from official documents, listed under `sources`.

```http
GET  /api/v1/exam-predictors
GET  /api/v1/exam-predictors/{exam}/options
POST /api/v1/exam-predictors/{exam}/predict
```

- `predict` body: `{value, category, max_score?, course?, state?, quota?, gender?: "Female"|"Male", limit?: 1-500}`.
  `value` is a rank, percentile or score (see `metric` in options); `max_score` is needed when an exam's scores have
  different maximums. `course` matches any part of the course name. For exams with `domicile: true`, `quota` is the
  student's home state and adds the seats kept for it.
- Answer: `{exam, metric, year, round, total, colleges: [{college, city, state, chance, cutoff, courses: [...]}]}`.
  `chance` is `High`, `Medium` or `Low` against a closing cut-off, `Eligible` against a published minimum.
- After changing a data file, run `python -m scripts.export_exam_predictors <Website>/src/data/examPredictors`.

## College name search

`GET /api/v1/college-search?q=vit%20pune&limit=20` returns `{results: [{id, college_name, university_name, state,
district, college_type, university_type}]}` over 71,642 colleges. The list is stored as compressed shards in the
`collegeDirectory` collection (`scripts/college_search/import_colleges.py`) and searched in memory.

## Website visits

- `POST /api/v1/visits/track`: `{source, referrerUrl, landingPage, utmSource, utmMedium, utmCampaign}`, public.
- `GET /api/v1/visits/referrers?period=24h|7d|30d` or `?date=YYYY-MM-DD` (UTC): admin login (`superAdmin` or `marketing`).

Each visit is stored in `siteVisits` and counted into hourly totals in `siteVisitHours` (`{hour}-{0..15}`, split by
combination); reports read only the totals. `source` must be one the website sends (else `referral`), `referrerUrl`
is kept only if it is an http(s) link and `landingPage` only if it starts with `/`; oversized fields get 422.
`scripts/visits/import_neon.py --after-id N` copies later rows of the old Neon table.

## Study abroad matcher and career assessment

`POST /api/v1/study-abroad/predict` and `POST /api/v1/career-assessment`. Both need a ProCounsel login (Bearer JWT,
401 without), `OPENAI_API_KEY`, and answer errors in `detail`. Limits: per IP address, per student per IST day
(`STUDY_ABROAD_DAILY_LIMIT` 5, `CAREER_ASSESSMENT_DAILY_LIMIT` 3) and in total per day (`STUDENT_AI_DAILY_CAP` 500 per
tool), counted in `studentAiUsage`; over a limit gives 429, and a failed AI call is not counted.
Models: `OPENAI_STUDY_ABROAD_MODEL`, `OPENAI_ASSESSMENT_MODEL`.
