# Query tools evaluation

Questions about layoffs, put to a model that has only our MCP server.
The latest scores are in [docs/evals/query-tools.md](../../docs/evals/query-tools.md).

```bash
uv sync --extra dev
uv run python -m benchmarks.query_tools.run validate   # free, a few seconds
uv run python -m benchmarks.query_tools.run ask --model claude-haiku-5-5
uv run python -m benchmarks.query_tools.run report
```

`validate` needs no model. It makes the expected call for each question and compares the
result with an answer worked out separately in pandas, so run it after any change to
`warn_v2/api/query_tools.py`. Add `--database-url` with an empty Postgres database to check
the SQL that production runs.

`ask` needs [Claude Code](https://code.claude.com/docs) and uses your login and its quota.
It starts the real server on the snapshot and opens one fresh session per question, with no
other tools, settings or memory. `--only <id>` runs a single question.

| File | |
|---|---|
| `questions.py` | The questions, how each answer is computed, and the calls that answer it |
| `snapshot.py` | The pinned dataset revision, loaded into a database |
| `grade.py` | Scoring; plain comparisons |
| `results/` | Each model's calls and answers from the last full run |
