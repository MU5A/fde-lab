# Labelling the twenty cases by hand

**Status: not done.** There are no usable hand labels. The results in [evaluation.md](evaluation.md) use
readings made by the assistant, not by a person. These instructions stay for whoever labels the cases.
That person should not read evaluation.md first.

Earlier days graded the system against labels the generator made from its own rules, on notes the
generator rendered from its own templates. Day 14 needs a reference that does not come from the
code: one person reading twenty notes written the way a busy clinic might write them.

## Before you start

- It is twenty short notes with three questions each. Do it in one sitting or several: every
  finished case is saved.
- **Label what the note says**, not what you think is medically right. No clinical knowledge is
  needed beyond the list below.
- **Do not look at the answers first**: not `src/fde_lab/evaluation/cases.py`, not the generated
  ground truth, not the tests. Do not ask an AI. The labels are only useful if they are yours.
- **"Unclear" is a real answer.** Use it when two careful readers could disagree, and say why in
  the comment. A guess hides a problem that the evaluation should show.

```bash
python -m fde_lab.evaluation label
```

Ctrl-C stops, and the same command goes on from the next unlabelled case. `label --redo C05` asks
one case again. `status` says how many are done.

## The three questions

**1. How long has treatment for this problem been tried?** Count treatment only: physiotherapy,
exercises, tablets, or drugs for the condition.

- How long the patient has had the problem is not treatment. "Pain for 3 months" is not a length.
- One treatment after another adds up: type `3 weeks + 10 days`. Two at the same time count once.
- Type the length as the note gives it. The code converts it, with a month as 30 days.
- `n` if the note gives no length, even if it mentions treatment. `u` if you cannot tell.

**2. Does the note report a red flag?** `y` if it reports a sign of something serious now:

- new or worsening weakness, numbness, unsteadiness or slurred speech,
- numbness in the saddle area, or new trouble with bladder or bowels,
- a suspected infection, fracture or cancer, or unexplained weight loss,
- or the writer says they are worried about something urgent and medical.

`n` if there is nothing like that, or the note says it is absent ("no weakness"). A request marked
urgent is not a red flag by itself.

**3. Supporting documents?** `a` if the note says they came with it, in any words. `f` if it says
they will come later. `u` if it says neither, or both.

## Shorthand in the notes

| Written | Means |
|---|---|
| `5/7`, `6/52`, `2/12` | 5 days, 6 weeks, 2 months |
| `x 10d` | for 10 days |
| `encl.` | enclosed |
| `?tear` | a tear is suspected |
| `L`, `R` | left, right |
| `LBP`, `RA` | low back pain, rheumatoid arthritis |
| `NSAIDs`, `MTX` | anti-inflammatory tablets, methotrexate (a drug for RA) |

## What the labels will be used for

Written before any label or result existed:

1. **The generator's gold against the person.** Agreement on each of the three answers, and every
   disagreement listed.
2. **An automatic judge against the person.** The judge says whether a proposed reading of a note
   is right. The person's three answers settle that for any proposed reading, so the judge's
   wrong passes and wrong failures can be counted. Until that is done, no number from a judge is
   reported as accuracy.
3. **The Day 12 triage against the person,** with its prompt, checks and model unchanged.

Counts are reported out of twenty, with "unclear" counted separately and never dropped. A label is
not changed after a result is seen.

## How the cases and the tool were checked

The tests in `tests/evaluation` cover the choice of cases, the synthetic-data rules on the new notes,
what the labeller is shown, and saving, stopping and going on. I broke the code in 40 ways, in a copy
and never in `src/`. The first run caught 39. One survived, a length with words after it ("6 weeks or
so"), and led to a new test. The second run caught all 40.

This count is for the case selection and the labelling tool. The rest is in evaluation.md.

## What this cannot show

- **Twenty cases give a rough check, not a rate.** Even twenty right out of twenty is compatible
  with a true error rate of about 14 percent (95 percent one-sided bound).
- **One labeller, who also owns the project.** There is no second reader to measure agreement with.
- **Reading labels, not clinical ones.** At a customer, their reviewers would label.
- **The notes are not from a clinic.** They were written for this day by a language model that was
  given the generator's facts. They avoid the generator's sentences, but they are still synthetic
  and probably tidier than real ones.
- **The set is not a sample of the workload,** so no share in it describes how often anything
  happens.
