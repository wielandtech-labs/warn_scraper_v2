# Query tools: evaluation

Can a model answer questions about layoffs with the [WARN Index MCP server](../mcp.md)?
54 questions: 45 with an answer in the data and 9 where the right
answer is to say the data can't tell.

| Model | Right tool | Right arguments | Right answer | Rightly declined | Cost | Median time |
|---|---|---|---|---|---|---|
| claude-sonnet-5-6 | 45/45 | 44/45 | 43/45 | 9/9 | $1.01 | 3 s |
| claude-haiku-5-5 | 45/45 | 45/45 | 45/45 | 9/9 | $0.05 | 2 s |

Run 2026-12-31 with Claude Code 2.1.358, effort medium, one attempt per question. Made by
`benchmarks/query_tools`; its README says how to repeat it.

## What is measured

- **Right tool, right arguments**: at least one successful call matches a call we listed for
  the question, with every filter and no extra one. A model can get the answer another way
  and still miss here.
- **Right answer**: exactly equal. No partial credit, and no model does the grading.
- **Expected answers** are computed with pandas from the raw snapshot, not with our tools.
  On the same snapshot the tools agree with pandas on all 44 questions that one call
  can answer.
- **Data**: [our public dataset](https://huggingface.co/datasets/warn-index/us-warn-layoffs) at revision
  `36ac27a41a4f`, taken 2026-12-28.
- **Cost** is what Claude Code reports at API list prices.

## Every miss

| Model | Question | Missed | Expected | Said |
|---|---|---|---|---|
| claude-sonnet-5-6 | How many WARN notices has Kmart filed in total? | answer | 617 | 716 |
| claude-sonnet-5-6 | How many notices has the data got for Yellow Corp in 2023? | args, answer | 104 | 115 |

## Limits

- We wrote the questions knowing the tools. Real ones are vaguer.
- One attempt each: expect a question or two of difference between runs.
- A first run found two wrong questions. We had marked Detroit's total as unanswerable, and a
  model worked it out. We had expected 0 closures in Ohio, where no notice says whether it is
  one. Both were corrected, and the tools now warn about unlabelled notices and about missing
  years. The scores above are from after those changes, on the same questions, so they are not
  a test on unseen ones.
- The snapshot has no company ids, so companies here are distinct names, and leaves out the
  industry codes we can't confirm, as the tools do.
