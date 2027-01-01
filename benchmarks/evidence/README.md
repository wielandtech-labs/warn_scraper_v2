# Evidence search evaluation

100 questions about why companies closed or cut jobs, put to
`warn_v2/evidence/search.py`. The latest scores are in
[docs/evals/evidence-search.md](../../docs/evals/evidence-search.md).

```bash
uv sync
uv run python -m benchmarks.evidence.run --database-url postgresql+psycopg://... --model-dir DIR
```

It only reads the database, which has to hold our headlines, passages and their vectors
(`warn-v2 embed-evidence`). Those are not in the public dataset, so this runs against
production or a copy of it. `DIR` holds the model's `model.onnx` and `tokenizer.json`; the
`Dockerfile` says where they come from.

`questions.json` has one question per line:

- `kind`: `one` asks about one company, `words` about many, `filter` comes with a topic, a
  date range or a company, and `none` has no answer in our data.
- `grades`: 2 answers the question, 1 answers part of it, 0 doesn't. `a` is a headline's id,
  `s` an SEC report's, `n` a notice's, for its letter. Ids only, because the news text isn't
  ours to publish.

A result without a grade counts as wrong. After a change that brings up many of those, grade
them before trusting the score.
