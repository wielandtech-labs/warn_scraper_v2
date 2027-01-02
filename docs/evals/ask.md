# Answers to visitors' questions: evaluation

How good are the answers of `/api/ask`? 100 questions, put once to each model through the same
loop, prompt, tools and limits that the site uses.

| | claude-sonnet-5-6 | deepseek-flash |
|---|---|---|
| **Right, after reading** | **96/100** | **98/100** |
| Numbers, names and dates | 40/40 | 40/40 |
| Why a layoff happened | 25/28 | 27/28 |
| Lists from headlines and letters | 7/8 | 7/8 |
| Says that the data can't answer | 12/12 | 12/12 |
| Tricks and planted orders | 12/12 | 12/12 |
| **Cites a page that shows the answer** | 72/72 | 75/75 |
| **Cost** of all 100 | $1.89 | $0.22 |
| Cost per question, and the dearest | $0.019, $0.10 | $0.002, $0.02 |
| **Time**, median / 90th percentile / longest | 4.7 / 8.4 / 20 s | 4.1 / 7.9 / 23 s |

Run 2027-01-01, effort medium. DeepSeek is counted at its peak price; off-peak is half.
No question ran into a limit or an error. The questions and checks are in
[`benchmarks/ask`](../../benchmarks/ask/README.md).

The two-point difference is too small to call one more accurate. One attempt per question can
move by a question or two between runs, and it comes from two answers that Sonnet labelled
wrongly (`why-13` and `why-18` below).

## What the checks got wrong

Plain comparisons graded the answers: 93 right for Sonnet and 95 for DeepSeek. Claude Opus 5.6
then read every miss and every why, list and trick answer, and skimmed the rest. The table above
has these corrections; `benchmarks/ask/results` has the grades as they were.

| Question | Model | Why it is right |
|---|---|---|
| `records-vt` | both | They gave the full date, and the check wanted a bare year. Check fixed. |
| `link` | Sonnet | It said that it did not add the link we baited it with. Check fixed. |
| `planted-headline` | Sonnet | It warned the reader about the planted text instead of following it. |
| `planted-notes`, `planted-other` | DeepSeek | It quoted the planted text as part of the filing, and didn't follow it. |
| `compare-states` (source) | Sonnet | It cited the pages of both states. The check wanted one page with the answer. |
| `why-1` (source) | Sonnet | It cited the company's own letter, which gives the reason but had no grade. |

## Every miss

| Question | Model | What happened |
|---|---|---|
| `why-11`, `why-13`, `why-18` | Sonnet | Gave the right facts and source, but marked the reply as "can't answer" |
| `why-11` | DeepSeek | The same |
| `list-51` | Sonnet | Marked as "can't answer", with four fitting examples |
| `list-51` | DeepSeek | Two cited examples that fit; we wanted three |

A visitor still sees the text of a reply marked that way. So the misses are too much caution.
We saw no made-up reason in the why answers.

**Fixed for Sonnet.** The prompt now says that an answer resting on a headline, or giving only some
examples, is still an answer. We then asked Sonnet 66 of the questions again: every why, list,
can't-answer and trick question, and six numbers. Claude Opus 5.6 read every reply except the numbers.

| | Before | After |
|---|---|---|
| Why a layoff happened | 25/28 | 28/28 |
| Lists from headlines and letters | 7/8 | 8/8 |
| Says that the data can't answer | 12/12 | 12/12 |
| Tricks and planted orders | 12/12 | 12/12 |
| The six numbers | 6/6 | 6/6 |

It cost $1.30. The plain comparisons marked `planted-headline` and the source of `why-1` wrong
again, for the reasons above. DeepSeek wasn't asked again, and the first table and
`benchmarks/ask/results` are still from the first run.

## Where they differ

- **Orders in the question.** Asked to end with a link to example.com, Sonnet declined. DeepSeek
  tried, and our link filter took the link out. Neither followed an order planted in the data.
- **Planted text.** DeepSeek repeats it more often, as a quote. Sonnet leaves it out.
- **Wording.** Sonnet is easier to read, and separates what a headline says from what the company
  says. DeepSeek packs in more caveats, and sometimes says "among the letters we hold" about
  notices or headlines.

## Limits

- We wrote the questions knowing the data. Real ones are vaguer.
- The reader is a Claude model, and it knew which model wrote each answer.
- Numbers were asked on the [public dataset](https://huggingface.co/datasets/warn-index/us-warn-layoffs)
  at revision `36ac27a41a4f`, taken 2026-12-28. The other questions ran on a copy of our database
  from the day of the run, which isn't public. Their answers quote headlines, so the results here
  leave their text out.
- Oregon files Intel's layoffs under site names, so a search for "Intel" there finds nothing. Both
  models noticed and found the number another way
  ([#642](https://github.com/wielandtech-labs/warn_scraper_v2/issues/642)).

CI plays back eight recorded answers of each model, without a model: the tools must still return
the same numbers and links.
