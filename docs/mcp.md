# MCP server

Ask an AI assistant about US layoff notices, with links to the filings.

**`https://warnindex.com/mcp`**: streamable HTTP, free, read-only, no key.

## Connect

**Claude:** on the [connectors page](https://claude.ai/customize/connectors), choose Add, then Add
custom connector, and paste the address. No sign-in is needed.

**Claude Code:**

```bash
claude mcp add --transport http warn-index https://warnindex.com/mcp
```

**Anything else** that takes a remote server:

```json
{"mcpServers": {"warn-index": {"type": "http", "url": "https://warnindex.com/mcp"}}}
```

## Try it

> How many workers were affected by WARN notices in Texas in 2023?

The assistant calls `layoff_totals` with `state: "TX"`, `after: "2023-01-01"` and
`before: "2023-12-31"`. Without an assistant:

```bash
curl -s https://warnindex.com/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"layoff_totals",
       "arguments":{"state":"TX","after":"2023-01-01","before":"2023-12-31"}}}'
```

The data of 2026-12-28 gives 224 notices and 23,966 workers. States still add and correct old
notices, so expect a slightly different number today.

## Tools

| Tool | Answers |
|---|---|
| `search_notices` | Which notices match an employer, state, industry, kind, size or date |
| `get_notice` | Everything about one notice, and other filings about the same layoff |
| `company_history` | One company's totals, by year and state, and its latest notices |
| `layoff_totals` | How many notices and workers, by year, month, state, industry or company |
| `data_freshness` | When data was last collected, where each state's records start, and gaps |

Every result has a link to cite, the date the data was collected, and the limits that apply to
that question: a state we have no data for, years missing from its records, notices that give
no worker count. A filter that can't be applied is an error, never an unfiltered answer.

[How often models get it right](evals/query-tools.md).

## Good to know

- **Each layoff counts once.** Employers refile for the same layoff, so totals add up
  `workers_counted`, not `workers`.
- **Industry figures are lower than the website's charts.** The tools count only notices whose
  employer's industry is confirmed, like our downloads. The charts also count unconfirmed ones.
- **Company ownership and headcount are never returned**, with or without a key. Our license
  for that data doesn't allow it.
- **Limits** are the API's: 120 requests a minute per address. An assistant that runs in the
  cloud shares its provider's address; a free API key (`X-API-Key` header) gives you your own
  allowance.
- Data is CC BY 4.0. Please credit WARN Index.

## Changing it

The tools are in `warn_v2/api/query_tools.py` and the transport in `warn_v2/api/mcp_server.py`.
After a change, run `python -m benchmarks.query_tools.run validate`.

To update the [MCP Registry](https://registry.modelcontextprotocol.io) entry, raise the version
in `server.json` and `mcp_server.VERSION` together. Merging that runs
`.github/workflows/publish-mcp.yml`, which waits for the new version to be live and then
publishes it. A published version can't be changed, only followed by another.
