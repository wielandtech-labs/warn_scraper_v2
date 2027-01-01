# Evidence search: evaluation

Which search finds the headline, SEC report or filing letter that says why a company closed
or cut jobs? 88 questions with an answer in our data, scored on the first 10 results.

| Search | nDCG@10 | Recall@10 | First result answers it | Nothing right |
|---|---|---|---|---|
| By words (Postgres full-text) | 0.338 | 0.405 | 23% | 27 |
| **By meaning (bge-base)** | 0.580 | 0.700 | 40% | 6 |
| By meaning (bge-small) | 0.553 | 0.654 | 40% | 8 |
| Words and bge-small, re-ranked by MiniLM | 0.607 | 0.674 | 50% | 10 |

We use bge-base. The re-ranker's lead over it is within chance (+0.027, 95% interval −0.016
to +0.071), and it would be a second model to run. Against words the gain is +0.242 (+0.173
to +0.313).

It isn't better everywhere (nDCG@10):

| Questions | By words | By meaning |
|---|---|---|
| About one company (50) | 0.418 | 0.773 |
| About many companies (26) | 0.056 | 0.261 |
| With a topic, date or company filter (12) | 0.613 | 0.468 |

So the word search stays as a second way to look.

Run 2027-01-01 on 49,705 headlines, 424 passages of SEC reports and 2,729 of letters. The first
two rows come from `benchmarks/evidence`, which runs the site's own code; its README says how to
repeat it. The others were one-off scripts.

## What is measured

- **nDCG@10**: 1 when the best results come first, full answers counting three times as much as
  partial ones. **Recall@10**: how many of the right ones are in the first 10.
- **Grades**: we marked answers while writing the questions. Then the first results of every
  method went to four Claude agents, 2,697 in all, without saying which method found them. We
  checked a sample and agreed with it.
- Copies of a story on several sites count once.

## Limits

- We wrote the questions ourselves, often with the headline in view, which favours shared words.
- Only 12 questions have a filter, so that row can change with a few more.
- Twelve more questions have no answer in our data. Both searches still return something for
  them, so whoever uses the results has to judge whether they answer the question.
- A right answer that no method found isn't counted as missing.
