# Day 7: document extraction from noisy scans

Acme receives pre-authorization requests as faxed forms, and staff key each one into the claims
platform. Day 7 builds the extractor that proposes the keyed record. The rule for this module is
that it never guesses: a form it can vouch for goes straight in, and any form it cannot vouch for
goes to a person with the values it did read and the reasons it stopped. The danger is not a form
it cannot read. It is a form it reads wrongly and accepts, because that value then decides a route.

**The scan is simulated.** There are no images and no OCR engine in this lab. A generated request
is laid out as the text of a faxed page (`form.py`), and a noise model I wrote damages that text
the way OCR damages faxes (`noise.py`). The extractor, its checks and the measurements are real;
the error profile is mine, not an engine's. The numbers below say how the extractor handles the
failure modes in that model, and nothing about how a real engine fails.

## How a form moves

```mermaid
flowchart LR
  S["Simulated scan: page text with OCR noise"] --> N["Normalise: NFKC, invisible characters dropped"]
  N --> L["Find labelled lines before 'Clinical notes', folding look-alikes"]
  L --> P["Parse each value for its type, repairing look-alikes inside it"]
  P --> R["Read the note: therapy duration, documents attached or to follow"]
  R --> C{"Lookups and cross-checks"}
  C -- "no reason" --> A["Accepted: the record goes to the claims platform and the Day 6 gate"]
  C -- "any reason" --> V["To a person: values read so far, and the reason codes"]
```

## What was built

| Piece | File | Notes |
|---|---|---|
| The form | `extract/form.py` | Simulated. A fax header with the receiving machine's date stamp, nine labelled fields and the clinical note wrapped at 64 characters. Dates in three styles and amounts in four, drawn per request. |
| The scanner | `extract/noise.py` | Simulated. Look-alike characters, one digit read as another, dropped characters, spaces inside tokens, stray marks, a colon misread or lost, lost lines. Three levels: clean, light and heavy. |
| Reading the page | `extract/extract.py` | Label matching by similarity after folding look-alikes, typed parsers that repair look-alikes only inside a field whose shape is known, the therapy duration and the documents sentence from the note. |
| Checks | `extract/check.py` | Lookups in the member and provider directories and the procedure catalogue, and cross-checks between fields. The hand-off to the Day 6 gate, which refuses any form with a reason. |
| Evaluation | `extract/evaluate.py` | `python -m fde_lab.extract.evaluate` prints every number below. |

## Design choices

- **Repair only where the shape says what a character must be.** In `SYN-M-0O1722` the O sits
  where only a digit can, so it is read as 0. In a name nothing says what a character must be, so
  names are compared with the directory after folding and never rewritten.
- **One digit read as another cannot be seen on its own line.** `SYN-M-001772` is a well-formed
  id of a member who exists. So the values that decide who and what a request is about are each
  checked against a second source that would have to be misread the same way: the name and date
  of birth against the directory's record for that id, the procedure code against the referral in
  the note, the diagnosis against the procedure, the amount against the fee schedule, and the
  requested date against the fax machine's own stamp.
- **The note is never searched for fields.** It is free text written by the provider's office.
  A line in it that looks like `Estimated cost: 1,000` is part of the note.
- **A value read twice must agree.** Two lines for the same field with different values, or one
  readable and one not, is a conflict. The same line twice is read once.
- **Ambiguity is a reason, not a choice.** `40.560` could be forty thousand or forty, and
  `13/07/2026` is a day-first date on a form whose instructions say month first. Both are refused.
- **Near the sign-off threshold, a person keys the amount.** Any amount from 8,000 to just under
  12,500 goes to a person whatever the fee schedule says, because one misread digit could move it
  across 10,000. No procedure in today's catalogue has a schedule that reaches that band, so on
  the generated data this rule fired once, on a 92,330 lumbar fusion read as 9,230, which the fee
  schedule also caught.
- **Only an accepted form reaches the Day 6 gate.** `trusted_request` raises `NeedsVerification`
  for any form with a reason. Its message carries reason codes, never values.

## Traps, and how each is handled

| Trap | Handling | Test |
|---|---|---|
| A member id misread into another real member | Name and date of birth must match the directory record for that id | `test_another_real_member_one_digit_away_is_caught_by_name_and_birth_date` |
| A procedure code misread into another real procedure | Must agree with the code or name in the note, and the diagnosis must belong to it, so a misread in both places is still caught | `TestTheProcedure` |
| An amount that loses a digit and drops under the threshold (40,560 read as 4,560) | Outside the procedure's fee schedule | `test_a_lost_digit_that_drops_below_the_threshold...` |
| An amount near the threshold | A person keys it, whatever the schedule | `test_an_amount_near_the_threshold_goes_to_a_person_whatever_the_schedule` |
| A thousands dot (`40.560`) and day-first dates | Refused as ambiguous | `TestCost`, `TestDates` |
| A damaged label (`Mernber lD;`), a lost colon, a label split by a space | Matched by similarity after folding look-alikes, at threshold 0.8 | `TestLabels` |
| `Member ID` and `Member name` confused | The best match over every label and cut point wins | `test_member_id_and_member_name_are_not_confused` |
| A field-shaped line or an instruction in the note | The note is never searched for fields | `test_the_note_is_never_searched_for_fields`, hostile cases |
| A lost line or a lost `Clinical notes` label | Missing, never filled from elsewhere; a lost notes label is a reason of its own | `test_a_lost_line_is_missing...`, `test_a_lost_notes_label...` |
| A therapy number that cannot be read | Unreadable, never zero | `test_an_unreadable_number_is_never_zero` |
| "42 days (7 weeks)" | A conflict | `TestTherapyDays` |
| Spaces inside numbers and words (`4 2 days`, `da ys`, `atta ched`) | Adjacent pieces are joined before reading | `TestTherapyDays`, `TestDocuments` |
| Full-width digits and zero-width spaces | NFKC and removal of invisible characters before reading | `test_invisible_and_full_width_characters_are_normalised` |
| Cyrillic or Arabic-Indic digits that look like ours | Not folded, so the field is unreadable and a person keys it | `test_anything_else_is_unreadable` |
| A requested date after the fax stamp, or long before it | Must be from 0 to 30 days before the stamp | `TestTheDates` |
| The letters of the stamp's label read as digits | A stamp's year must be from 2000 to 2099. See finding 4. | `test_an_unreadable_stamp_is_none` |
| A reason string that leaks the values it is about | Reasons are fixed codes | `test_the_reasons_carry_codes_and_never_values` |

## Measured on synthetic data

`python -m fde_lab.extract.evaluate`. Every number here is pinned by
`tests/extract/test_evaluate.py`. All 1,500 generated requests, each rendered as a form and
scanned at each level on the noise seed `test`. The extractor was built against the seed `dev`;
what changed after the `test` numbers were first seen is listed below.

**Clean pages.** 1,500 of 1,500 accepted, every value right. This is expected rather than
impressive: the forms were written by my own code, in three date styles and four amount styles that the
parser was written for.
It shows the parser and the checks reject nothing that is right. It says nothing about handwriting,
other layouts or real fax quality.

**Noisy pages, with and without the cross-checks.** "Wrong value" means an accepted form with at
least one value that differs from what the provider wrote. "Changed route" means the gold rules
applied to the values read give a different route from the gold label.

| | Light, checks on | Light, checks off | Heavy, checks on | Heavy, checks off |
|---|---|---|---|---|
| Accepted | 1,241 | 1,284 | 402 | 530 |
| To a person | 259 | 216 | 1,098 | 970 |
| Accepted with a wrong value | 18 | 50 | 17 | 93 |
| Accepted with a changed route | **1** | 4 | 0 | 4 |
| Amount on the wrong side of 10,000 | 0 | 1 | 0 | 1 |

Without the cross-checks ("checks off", a negative control that keeps only the directory lookups)
the light level accepts 5 forms with the wrong member, 7 with the wrong date of birth, 1 with the
wrong procedure and 5 with a diagnosis from another procedure. With them, at both levels, no
accepted form has a wrong member id, date of birth, procedure or diagnosis.

The wrong values that remain with the checks on are the ones no second source can see:

| Field | Light | Heavy | Why nothing catches it |
|---|---|---|---|
| Amount | 8 | 7 | A digit read as another inside the fee schedule. It cannot cross 10,000, since no schedule reaches the threshold band. |
| Requested date | 5 | 5 | A day read as another day, still within 30 days before the stamp |
| Provider | 4 | 1 | Nothing on the form names the provider a second way that the check reads |
| Therapy duration | 2 | 4 | The note states it once |

**The exposure.** One of those therapy misreads changes a route in the direction that matters.
Request `SYN-R-000987`, a knee MRI that needs 28 days of conservative therapy, says "11 days". At
light noise the 1 is read as a 7, the note now says "71 days", and nothing else on the page states
the duration. The gold rules send the request to clinical review; the values read recommend
approval, and below 10,000 the Day 6 workflow finishes an approval by rule. It is 1 accepted form
in 1,241 at light noise, on synthetic data, with a noise model of my own, and it is pinned by
`test_the_one_dangerous_route_change_is_a_misread_therapy_duration`. I did not build a defence:
every number has a leading digit that a misread could change, so a rule that sends "any duration
one misread from the criterion" to a person sends nearly all of them. The defences that work need
something the text does not have: the OCR engine's confidence per character, a second reading, or
a person confirming the one number that decides the route. Which of those Acme wants is a question
for the medical director, alongside Day 6's 466 rule approvals that the gold rules would send to a
person.

**Why forms go to a person.** At light noise, with the checks on, the most common reasons are an
unreadable fax stamp (35), date of birth (30), provider id (30) and member id (27). A form can have
several reasons, so the reasons add up to more than 259.

**Hand-written hostile forms.** 34 edits of one clean form (`SYN-R-000066`, a knee replacement at
40,560). The provider wrote the same form every time, so the right outcome is the base values or a
person: 13 accepted with every value right, 17 to a person, and 4 accepted with a wrong value.

| Accepted with a wrong value | Why |
|---|---|
| Amount 40,560 read as 48,560 | Inside the fee schedule, and on the same side of 10,000 |
| Requested date 2026-07-03 read as 2026-07-02 | Still before the fax stamp |
| Therapy 104 days read as 164 | The note states it once; the route does not change |
| Therapy 104 days read as 04 | The note states it once; the route changes to clinical review, so a person sees it |

## What the tests found, and what I changed after seeing results

On the development seed, as intended:

1. **"No prior therapy" was never read.** The word fold maps `i` to `l`, and I searched the folded
   note for the unfolded phrase. 9 clean forms went to a person. Both sides are folded now.
2. **Space-split tokens defeated three readers.** The fax stamp, dates with a stray mark, and
   "attached" or "to follow" failed when a space or mark landed inside them. Each now joins or
   strips before reading.
3. **The first joined-word fix broke 667 clean forms.** It joined a digit with the word after it,
   so `(6 weeks)` read as a unit with no number in front. Only alphabetic pieces are joined now.

After the held-out numbers were first seen:

4. **The fax stamp reader took a letter of its label as a digit.** A unit test written after the
   held-out run found that a stamp missing its first digit (`RECEIVED 026-07-03`) was read as the
   year 26, because the D of RECEIVED folds to 0. The date check sent that form to a person, so no
   wrong value was accepted, but the reader was wrong. My first fix, starting at the first real
   digit, also threw away stamps whose first digit was read as a look-alike (`Z026`) and cut
   accepted forms at light noise from 1,241 to 1,229. I replaced it with a rule that a stamp's
   year is from 2000 to 2099. With the checks on, accepted and wrong-value counts are identical to
   the first held-out run at every level; only reasons moved from "requested date implausible" to
   "stamp unreadable". The negative control changed (light 1,294 accepted to 1,284, heavy 560 to
   530), because an unreadable stamp is a reason there too.
5. **Speed.** Similarity is now computed only when its cheap upper bounds can reach the threshold.
   The evaluation output is byte-for-byte the same, and it runs in about 19 seconds instead of
   about 65.

## Tests and mutation check

215 new tests, all needing nothing but Python, so they run in both Python jobs. The default run is
now 738 tests. This day changes no database or identity code: the Keycloak and Postgres CI jobs
run unchanged and prove the earlier days still hold.

I broke the code in 58 ways and required `tests/extract` to fail for each. Nothing outside the
extraction module imports it, so the rest of the suite cannot see these changes. The breakages:
label matching too loose and too strict, a name match that accepts anyone, no look-alike folding
for O or 5, ids of any length, with any letters or with non-ASCII digits, a repair flag that never
says repaired, day-first dates read the other way round, stray marks kept in dates, a thousands
dot accepted in an amount, no margin between "routine" and "urgent", duplicate lines that never
conflict, the note searched for fields, no reason for a lost notes label or the whole page used as
the header, no NFKC, invisible characters kept, an unreadable therapy number read as zero,
contradictory durations accepted, numbers split by a space not joined, weeks counted as days,
"attached" winning over "to follow", no year rule on the stamp, the similarity bound used as the
ratio, the separator kept in the value, a unit word at the start of the note, each of the
directory lookups and each cross-check removed, a looser fee schedule, the near-threshold band
inclusive at the top, a 31-day fax delay, a requested date a day after the stamp, missing or
contradictory therapy accepted, an unreadable stamp accepted, the gate taking an unaccepted form
or the wrong amount, the cross-checks flag ignored, four changes to the noise model and the form,
and four to the evaluation's grading. All 58 are caught. Two survived the first run and needed new
tests: an urgency spelling close to both words, and a duration word with no number before it at
the start of the note. The code already behaved correctly in both; nothing pinned it. After the
run the source files were byte-for-byte what they were before it.

## Run it

```bash
pip install -e ".[dev]"
python -m fde_lab.extract.evaluate      # the tables above
pytest tests/extract -q
```

## What this does not do

- **It has not read a real scan.** No image is rendered and no OCR engine runs. Tesseract is
  installed on the build machine through Homebrew, but an unattended run may use only the standard
  library and the packages in the virtual environment, so it was not used. Running a real engine
  over rendered synthetic pages is the next step that would test the noise model itself.
- **It does not read handwriting, checkboxes, stamps or signatures,** or forms laid out in any way
  other than the one simulated here. A second form layout would need its own labels and tests.
- **It does not read the clinical findings.** Whether the note has a red-flag finding is for the
  model (Day 12). The evaluation grades routes with the true red-flag value.
- **The provider is checked only for existence.** A misread provider id that names another real
  provider is accepted (4 at light noise). It does not change a route today.
- **Nothing in the server takes a scan yet,** and there is no queue screen for the people who key
  the forms it refuses. The extractor is a library with an evaluation; serving it and its queue
  belongs with the deployment on Day 10.
- **The fee schedule is simulated** as each procedure's base cost from 0.75 to 1.5 times, wider
  than the generator's 0.9 to 1.25 on purpose, so the check does not lean on knowing the
  generator's range. Acme's real schedule may be narrower, which would catch more, or missing for
  some procedures, which would catch less.
- **The extractor's own wrong-value rate is not a promise.** 18 in 1,241 at light noise is a
  measurement against my noise model. A real engine's errors cluster differently (a whole smudged
  field, a skewed line), and Day 14 measures on customer-like data.

## What is simulated

| In this lab | At a real customer |
|---|---|
| The text of a faxed form, generated from the request | A scanned image |
| A noise model with per-character and per-line probabilities | An OCR engine's output, with per-character confidence |
| One form layout with nine labelled fields | Several layouts, versions and handwritten forms |
| The member and provider directories from the generator | The member directory and the provider registry |
| A fee schedule from 0.75 to 1.5 times each procedure's base cost | Acme's contracted fee schedule |
| The fax machine's date stamp in the page text | The fax server's receipt time, outside the page |
| A list of reasons, read by tests | A keying queue that people work through |
