# Exam cut-off datasets

One JSON file per exam, read by `api/exam_predictors.py`.

```
{
  "exam": "<slug>",                 // jee-advanced, mh-cet-law, cuet-ug, cuet-pg, xat, snap, nmat, cmat, mat, gmat, clat, mah-mba-cet
  "metric": "rank|percentile|score",// what `cutoff` is; rank = lower is better, the others = higher is better
  "maxScore": 800,                  // score metric only, when every row shares one maximum
  "year": "2026",                   // admission cycle of the figures
  "round": "Round 6 (final)",       // null if it does not apply
  "retrievedAt": "2026-12-24",
  "sources": [{"title": "", "publisher": "", "url": ""}],
  "notes": ["plain-English caveats a student must know"],
  "quotaRule": "domicile",          // optional: `quota` is the home state a seat is kept for
  "rows": [{
    "college": "", "city": null, "state": null,
    "course": "",
    "category": "General",          // as published, consistently spelled
    "quota": null, "gender": null,  // only when the source separates them
    "cutoff": 0,
    "maxScore": null,               // score metric only, when it differs by row
    "kind": "closing|minimum",      // closing = last admitted/allotted; minimum = published eligibility/shortlist floor
    "year": null, "round": null,    // only when different from the file's
    "note": null,
    "source": 0                     // index into sources
  }]
}
```

Rule: every row is a figure printed in its source. Nothing is estimated, averaged or filled in.

`"categoryRule": "generalForAll"` (optional): institutes with one figure for everyone are stored as `General`, or as
`Reserved category` for one shared by OBC, SC and ST. Students whose own category has no figure are compared with those.

CUET rows carry `university`; the student picks one, because each adds up different papers. `ownStudentQuotas` says which
`quota` values are only for (`only`) or closed to (`not`) the students of a university.
