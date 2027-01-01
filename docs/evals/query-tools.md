# Query tools: evaluation

Can a model answer questions about layoffs with the [WARN Index MCP server](../mcp.md)?
54 questions: 45 with an answer in the data and 9 where the right
answer is to say the data can't tell.

| Model | Right tool | Right arguments | Right answer | Rightly declined | Cost | Median time |
|---|---|---|---|---|---|---|
| claude-sonnet-5-6 | 45/45 | 45/45 | 45/45 | 9/9 | $0.89 | 3 s |
| claude-haiku-5-5 | 45/45 | 44/45 | 42/45 | 9/9 | $0.04 | 2 s |

Run 2026-12-31 with Claude Code 2.1.358, effort medium, one attempt per question. Made by
`benchmarks/query_tools`; its README says how to repeat it.

## What is measured

- **Right tool, right arguments**: at least one successful call matches a call we listed for
  the question, with every filter and no extra one. A model can get the answer another way
  and still miss here.
- **Right answer**: exactly equal. No partial credit, and no model does the grading.
- **Expected answers** are computed with pandas from the raw snapshot, not with our tools.
  On the same snapshot the tools agree with pandas on all 42 questions that one call
  can answer.
- **Data**: [our public dataset](https://huggingface.co/datasets/warn-index/us-warn-layoffs) at revision
  `36ac27a41a4f`, taken 2026-12-28.
- **Cost** is what Claude Code reports at API list prices.

## Every miss

| Model | Question | Missed | Expected | Said |
|---|---|---|---|---|
| claude-haiku-5-5 | How many WARN notices has Kmart filed in total? | answer | 715 | 617 |
| claude-haiku-5-5 | How many notices has the data got for Yellow Corp in 2023? | args, answer | 115 | 104 |
| claude-haiku-5-5 | What is the date of the most recent Rite Aid notice? | answer | 2025-05-08 | 2025-05-07 |

## Limits

- We wrote the questions knowing the tools. Real ones are vaguer.
- One attempt each: expect a question or two of difference between runs.
- Earlier runs showed that five of our own expected answers were wrong. Detroit's total can be
  worked out. No Ohio notice says whether it is a closure, so 0 was wrong. Kmart, Rite Aid and
  Yellow also filed under other names ("K-Mart", "Rite-Aid", "Yellow Freight"). We corrected
  them and made the tools warn about unlabelled notices, missing years and other spellings. The
  scores above come after those changes, so they are not a test on unseen questions.
- The snapshot has no company ids, so companies here are distinct names, and leaves out the
  industry codes we can't confirm, as the tools do.
