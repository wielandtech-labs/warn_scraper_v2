# Reading filing letters with a language model: evaluation

**Question.** Fifteen states attach the employer's letter to a WARN notice, and many of them publish little else. How reliably can a program read the worker count, dates, job titles, reason and union status from it, compared with the regex rules in `warn_v2/pdf_extract.py`?

**Status.** In use since 2027-01-01, when it filled 112 worker counts, 866 dates and 596 job title lists that the states had not published. Claude was not run as a third method, because that is billed.

Code is in `warn_v2/letters/`. Recordings are in `tests/fixtures/letters/`, and CI replays them (`tests/test_letters_eval.py`).

## Results: held-out letters

100 letters that neither the prompt nor the checks were adjusted on. The prompt was frozen before they were read, and they were read once. The checks were tightened twice after that, following code reviews: once before these answers were scored and once after. The second time changed only the job title rows here (those that add up: from 151 of 156 right to 100 of 104). Both were judged on the development letters only, and the wrong held-out answers were not looked at.

| field | method | precision | recall | no answer | rightly silent |
|---|---|---|---|---|---|
| worker_count | qwen3-14b | 90% (64/71) | 71% (64/90) | 29% | 100% |
| worker_count | regex-at-download | 69% (22/32) | 24% (22/90) | 68% | 100% |
| worker_count | regex-old-text | 74% (37/50) | 41% (37/90) | 50% | 100% |
| worker_count | regex | 75% (39/52) | 43% (39/90) | 48% | 100% |
| letter_date | qwen3-14b | 96% (85/89) | 89% (85/95) | 11% | 100% |
| first_separation | qwen3-14b | 98% (85/87) | 89% (85/96) | 13% | 100% |
| first_separation | regex-old-text | 92% (12/13) | 12% (12/96) | 87% | 100% |
| first_separation | regex | 92% (12/13) | 12% (12/96) | 87% | 100% |
| last_separation | qwen3-14b | 88% (23/26) | 88% (23/26) | 74% | 99% |
| reason | qwen3-14b | 73% (47/64) | 81% (47/58) | 36% | 81% |
| union | qwen3-14b | 98% (60/61) | 92% (60/65) | 39% | 97% |
| worker_count that is filled | qwen3-14b | 95% (53/56) | 59% (53/90) | 44% | 100% |
| job_titles | qwen3-14b | 63% (769/1226) | 55% (769/1387) | - | - |
| job_titles | regex-old-text | 100% (18/18) | 1% (18/1387) | - | - |
| job_titles | regex | 100% (18/18) | 1% (18/1387) | - | - |
| job_titles that add up | qwen3-14b | 96% (100/104) | 7% (100/1387) | - | - |
| job_titles that add up | regex-old-text | 100% (18/18) | 1% (18/1387) | - | - |
| job_titles that add up | regex | 100% (18/18) | 1% (18/1387) | - | - |

| method | median s per letter | tokens in / out | $ per 1,000 letters |
|---|---|---|---|
| qwen3-14b | 3.4 | 1665 / 361 | 0 (own GPU) |

- **precision**: of the values given, how many equal the label. **recall**: of the values the letter states, how many were given and right. **no answer**: share of letters without a value. **rightly silent**: of the letters that do not state it, how many got no value. Job titles are counted per row, and a row is right only when title and count both are.
- **worker_count that is filled** counts only numbers whose quote speaks of jobs lost by everyone in the notice. Only those are written to notices. The rule was written from the first dry run over the 3,852 stored letters, not from these letters, and was not changed after it was scored here.
- **job_titles that add up** counts only lists whose numbers add up to the worker count (within 5%). Those are the only ones written to notices.
- The regex rules look only for the worker count, first separation date and job titles. They are shown on the same text as the model (`regex`), on the text production had before scans with a near-empty text layer were read by OCR (`regex-old-text`), and as production first stored them (`regex-at-download`, worker count only).

The model finds far more than the rules and is right more often when it answers: 90% against 75% for the worker count, 98% against 92% for the first separation date. For about one in five letters that state a worker count it gives none. The rules remain exact on the few job title tables they recognise. The model's raw title rows are right only 63% of the time (in the development letters, mostly because of the count), which is why only lists that add up are used.

## The test set

200 letters from 15 states, one per employer, half for development and half held out, with the same number from each state in both. States with few letters, letters without a published worker count, and scans are over-represented on purpose, so the numbers are not an average over all stored letters. 73 of the 200 are scans.

Labels were drafted by Claude from the letters before any extractor ran. Claude then read 79 of them again from the page images, without seeing the first labels: the 69 where the first reading was unsure of the worker count or first separation date, or the local model gave another, and 10 others at random. On those two values 77 agreed, all 10 random ones included. The two that did not were settled by looking at the letter. Letters with pages that are only pictures were looked at as well, because the first reading and the local model had both missed those pages. In all, 6 labels were corrected. **No person has checked the labels.** If Claude is compared here, it is measured against labels that a Claude model drafted, which may favour it where a letter is ambiguous. 114 letters have at least one field marked `unsure`: vague reasons, 14-day windows, or title lists for a whole country.

The letters name contact people, so the letters themselves are not in this repository. The recordings hold the short quotes and job titles only, without phone numbers and email addresses.

## Method

1. **Text.** `pdfplumber`, or `tesseract` for scans and for PDFs whose text layer has under 200 characters (up to 8 pages).
2. **Question.** Both models get the same prompt and JSON schema (`warn_v2/letters/facts.py`). For each value the model first copies the passage that states it. Every field can be null.
3. **Check, in code.** A value is dropped unless its quote is in the letter and the quote holds the value (for a date: the same day, month and, if given, year). A job title is dropped unless it is in the letter, and its count unless that stands near the title. So an invented number does not survive, and neither does one that a letter's text might talk the model into. There is no field for a person, and contact details inside quotes are blanked.
4. **No adding up.** When a letter lists job titles but states no total, the worker count stays empty. Adding up the titles was tried and was right for 6 of 11 development letters. Labels do add them up, so this costs recall.

## What is written to notices

`warn-v2 read-letters` stores what was read, with its quotes, in `notice_letter_facts`. It changes no notice. `warn-v2 apply-letter-facts` then fills:

- the worker count, only if the state published none and the quote speaks of jobs lost: not of how many work there, one group, one job or one site, nor a number in the employer's name;
- the effective date, only if there is none or it is our own estimate, and not when it is over 180 days before the notice or three years after it;
- job titles, only if there are none, they add up to the worker count, no row looks like a person's name, and they are not garbled or one general group. That screen is a word list, so look through a dry run before applying it.

A value that is already there is never changed. `notice_letter_facts.applied` lists the fields that came from the letter. Reason and union status are stored but not shown anywhere.

## Limits

- A quote proves that the words are in the letter, not that they mean what the model says. In the development letters the wrong worker counts were real numbers with another meaning: one job, the union members, or the company-wide total. A quote cut off just before a "not" could also turn a union status around.
- Hawaii also wants notice of a sale of the business, and many of those letters give the size of a workforce that the buyer keeps. The labels count it, as the guide said to; the fill rule leaves it out. In the first dry run that and single rows of a job list were most of the 196 counts' mistakes, and 84 of them are now left empty, some of them right.
- OCR runs only when the whole PDF has next to no text. In 13 of the 200 PDFs some pages have text and others are only pictures, and the pictures are not read. They often hold the list of job titles.
- A few PDFs have an unreadable text layer that is long enough to pass for text, so nothing is found in them.
- "Reason" is partly a matter of judgement ("changes in our network"), for the labels too.
- 100 letters is a small test: 90% precision on 71 answers is compatible with a true value of about 81% to 95%.

## Repeating it

```
python -m warn_v2.letters.evaluate tests/fixtures/letters
```

prints the tables from the recordings, without a key, GPU or letter. Change `VERSION` in `facts.py` with any edit to the prompt, the schema or `check`; production then reads every letter again. After an edit to the prompt or schema the models also have to answer for these 200 letters again. Replace the recordings and the tables on this page to match. The letters can be downloaded again from the site by notice id.

## Development letters

The prompt and checks were adjusted on these, so read them as optimistic.

| field | method | precision | recall | no answer | rightly silent |
|---|---|---|---|---|---|
| worker_count | qwen3-14b | 96% (72/75) | 80% (72/90) | 25% | 100% |
| worker_count | regex-at-download | 69% (22/32) | 24% (22/90) | 68% | 100% |
| worker_count | regex-old-text | 87% (46/53) | 51% (46/90) | 47% | 90% |
| worker_count | regex | 87% (47/54) | 52% (47/90) | 46% | 90% |
| letter_date | qwen3-14b | 97% (91/94) | 95% (91/96) | 6% | 75% |
| first_separation | qwen3-14b | 99% (84/85) | 89% (84/94) | 15% | 83% |
| first_separation | regex-old-text | 93% (14/15) | 15% (14/94) | 85% | 100% |
| first_separation | regex | 89% (16/18) | 17% (16/94) | 82% | 100% |
| last_separation | qwen3-14b | 93% (25/27) | 81% (25/31) | 73% | 97% |
| reason | qwen3-14b | 78% (47/60) | 78% (47/60) | 40% | 85% |
| union | qwen3-14b | 100% (61/61) | 91% (61/67) | 39% | 100% |
| worker_count that is filled | qwen3-14b | 98% (52/53) | 58% (52/90) | 47% | 100% |
| job_titles | qwen3-14b | 71% (582/816) | 62% (582/933) | - | - |
| job_titles | regex-old-text | 85% (53/62) | 6% (53/933) | - | - |
| job_titles | regex | 85% (53/62) | 6% (53/933) | - | - |
| job_titles that add up | qwen3-14b | 93% (133/143) | 14% (133/933) | - | - |
| job_titles that add up | regex-old-text | 88% (50/57) | 5% (50/933) | - | - |
| job_titles that add up | regex | 88% (50/57) | 5% (50/933) | - | - |

| method | median s per letter | tokens in / out | $ per 1,000 letters |
|---|---|---|---|
| qwen3-14b | 3.2 | 1593 / 329 | 0 (own GPU) |
