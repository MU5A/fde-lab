# Day 14: evaluation on customer-like data

Twenty held-out requests, with their notes rewritten the way a busy clinic might write them, were
put to the Day 12 model and to an automatic judge. Both failed on them, in ways the earlier
template notes had hidden.

**There are no usable hand labels.** The plan was for a person to label the twenty cases, so that
the judge could be calibrated against someone who did not write the code. A first round of hand
labels did not follow the notes and is not used. The reference readings here were made by the
assistant that wrote the notes and the code. So this day does **not** show that a judge agrees with
a person, and it gives no independent check of the generator's gold labels.

```bash
python -m fde_lab.evaluation.evaluate --replay tests/evaluation/data   # no model needed
python -m fde_lab.evaluation.evaluate --record tests/evaluation/data   # asks the local model
```

## What was built

| Piece | File | Notes |
|---|---|---|
| Case selection | `evaluation/cases.py` | Twenty held-out requests whose route depends on the note, five for each reason a note can lead to, taken by a fixed rule |
| Notes | `tests/evaluation/data/cases.jsonl` | Rewritten with shorthand, other durations, absent findings and "urgent" without a clinical reason |
| Reference | `tests/evaluation/data/reference.jsonl` | Three answers per note, by the assistant. Committed before any model read the notes |
| Labelling tool | `evaluation/labels.py` | For a person, when one labels the cases: see [labelling.md](labelling.md) |
| Judge | `evaluation/judge.py` | Says whether a proposed reading of a note is right |
| Evaluation | `evaluation/evaluate.py` | Live run with recorded replies, and a replay that recomputes every count |

The model is the one from Day 12, `qwen2.5:0.5b` at Q4_K_M, on this machine. Its triage prompt,
checks and rules are unchanged. It sees only masked text. Two live runs gave identical replies.

## Triage on the twenty notes

| | Cases |
|---|---|
| Answer passed every check and was used | 0 |
| Sent to a person: documents status not stated in the words the check knows | 15 |
| Sent to a person: the length is not in the note as the model gave it | 4 |
| Sent to a person: a number without a unit | 1 |

On the template notes 551 of 763 answers were used. Here none was. **I caused part of this:** the
check knows two phrases, "documents attached" and "documents to follow", and I wrote the notes
without either, so no answer could have passed. The zero shows that the check depends on exact
wording. It is not a rate to expect from a customer's notes.

What the model answered, before any check:

| Answer | Right | What a constant answer would get |
|---|---|---|
| Treatment length | 13 of 20 | 8 (always "not stated") |
| Red flag | 17 of 20 | 15 (always "no") |
| Documents | 15 of 20 | 15 (always "attached") |
| All three | 7 of 20 | |

- **The model did not read the documents status.** It said "attached" for all twenty.
- **It missed three of the five red flags**, and raised no false one.

### What the checks prevented

If the answers had been used as given, 9 of 20 cases would have had the right reason and 11 the wrong
one. Five of the wrong ones are approvals: two with documents missing, one with too little treatment
and two urgent cases with a red flag. The checks stopped all of them, and the price is that a person
reads every note. The obvious repair, accepting more phrases for the documents status, would not
be enough by itself: the model's answer to that question carries no information here.

## The judge

Each case gives four proposed readings: the reference, and the same with one answer changed. A
useful judge passes the first and fails the other three.

| Proposed reading | These notes | Template notes | Template notes, verdicts swapped in the prompt |
|---|---|---|---|
| Right | 20 of 20 passed | 20 of 20 | 9 of 20 |
| Wrong treatment length | 20 of 20 passed | 20 of 20 | 9 of 20 |
| Wrong red flag | 20 of 20 passed | 20 of 20 | 9 of 20 |
| Wrong documents status | 20 of 20 passed | 19 of 20 | 9 of 20 |

**This judge cannot be used.** It passed all 60 wrong readings of these notes. Reported alone, "the
judge passed 20 of 20 correct readings" would have looked like a perfect score.

I checked whether the prompt was the cause before writing this. The prompt names "correct: true"
first, so I swapped the order and changed nothing else, on the template notes only. The pass rate fell
from almost all to 9 of 20, and it is the same for right and wrong readings. The verdict follows the
wording of the prompt, not the note. No number from this judge is reported as accuracy anywhere.

## What I changed after seeing a result

- The swapped prompt and the count of routes without the checks were added after the first run, to
  explain it. The analysis planned in [labelling.md](labelling.md) contains neither.
- The planned comparison of the generator's gold labels with a person was not done.
- No prompt, check or rule was changed because of these results.

## Tests and mutation check

The 65 tests in `tests/evaluation` need no model. They recompute every count above from the recorded
replies. I broke the code in 79 ways, in a copy and never in `src/`: 40 in the case selection and
the labelling tool, and 39 in the judge, the evaluation and the question's wording. Two survived at
first, one in each group, and each led to a new test. All 79 are now caught.

This day changes no database or identity code. The other CI jobs prove the earlier days still hold.

## What this does not show

- **Agreement with a person.** See the top of this page.
- **A rate.** Twenty cases, balanced by design, say nothing about how often anything happens.
- **Real notes.** The notes were written by a language model that knew the generator's facts and the
  Day 12 checks.
- **That a judge cannot work.** One 0.5B model with one prompt cannot. A larger model was not on
  this machine and nothing was downloaded.
- **Shadow mode, retrieval abstention, search on customer-like questions, or scans.** Earlier documents
  pointed some of these at this day. They were not measured.

## What is simulated

| In this lab | At a real customer |
|---|---|
| Notes written by a language model from synthetic facts | Referral notes from clinics |
| Reference readings by the same assistant | Two or more of the customer's reviewers, working separately |
| Twenty cases balanced by reason | The 100-case golden set of the Day 1 plan, sampled from history |
