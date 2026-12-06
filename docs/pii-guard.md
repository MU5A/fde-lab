# Day 5: the PII guardrail proxy

Day 4 made sure the model is shown only what the caller may read. A reviewer may read clinical
notes, and those notes carry a patient's name, member id, phone number and sometimes an SSN, so
all of that reached the prompt. The rule for this module is that identifiers never reach the
model. They are replaced by placeholders before the call and put back in the answer afterwards,
and if anything identifier-shaped survives masking the model is not called at all.

## How a model call flows

```mermaid
flowchart LR
  P["Prompt built from checked passages"] --> N["Normalise look-alike and invisible characters"]
  N --> X["Neutralise placeholder-shaped input"]
  X --> D["Detect: patterns + roster + title rule"]
  D --> K["Replace each identifier with [KIND_n]"]
  K --> R{"Residue check: anything identifier-shaped left?"}
  R -- yes --> F["Fail closed: 500, kinds logged, model not called"]
  R -- no --> M["Model sees masked text only"]
  M --> B["Restore placeholders this call minted, never SSNs"]
  B --> A["Answer to the reviewer"]
```

The proxy has the same shape as a model, a function from prompt to text, so it wraps any model and
the assistant did not change. The server (`python -m fde_lab.auth` with a database) puts every
model call behind it.

## What was built

| Piece | File | Notes |
|---|---|---|
| Detection | `pii/detect.py` | Patterns for member ids, SSNs, phones and emails. A roster of full names from the member and staff directories (1,130 distinct names). A title rule for one or two capitalised words after Patient, Mr, Mrs, Ms or Dr. Overlapping detections merge into one span, named after the longest. |
| Masking and restore | `pii/proxy.py` | Typed placeholders such as `[PERSON_1]`. The same value gets the same placeholder within a call, so the model can still tell two people apart. The mapping lives in one call's local variables. |
| Residue check | `pii/proxy.py` | A blunter second check of the masked text: punctuation between names ignored, digit groups joined, member ids in any case. A hit raises `PiiBlocked`, which carries kinds and never text. |
| API | `auth/app.py` | `POST /ask` turns `PiiBlocked` into a fixed 500, `pii_guard_failed_closed`, and logs the kinds only. |
| Server wiring | `auth/__main__.py` | `guarded_model` puts the stand-in model behind the proxy. |
| Evaluation | `pii/evaluate.py` | `python -m fde_lab.pii.evaluate` prints every number below. |

## Design choices

- **Placeholders, not deletion.** A deleted name makes "is the patient's MRI approved" unanswerable
  and makes two patients in one prompt indistinguishable. A typed, numbered placeholder keeps both.
- **Restore everything except SSNs.** The reviewer could already read every restored value: it came
  from evidence that passed Day 4's access checks. The proxy guards the model boundary (the model,
  its provider and its logs), not the reviewer. No routing answer needs an SSN, so one is never
  put back, and the reviewer sees `[SSN_1]`.
- **Full names only.** A given or family name on its own is not matched, because single names
  collide with ordinary words (the roster includes Grace, Park and Victor). The cost is measured
  below: bare surnames leak.
- **Fail closed, not drop.** If the residue check finds something, the call is refused. Silently
  removing the suspicious text would hide a detector bug, and on its first run the residue check caught one.

## Traps, and how each is handled

| Trap | Handling | Test |
|---|---|---|
| A caller types `[PERSON_1]` and the answer shows a real name where they wrote it | Placeholder-shaped input becomes `(PERSON_1)` before masking. Measured before keeping the defence: without it, "what does [PERSON_1] mean?" came back as "what does" followed by the note's patient name. | `TestPlantedPlaceholders` |
| Full-width brackets that become a placeholder after normalising | Normalising runs before neutralising | `test_full_width_brackets_cannot_form_a_placeholder_after_normalising` |
| A model that invents or mangles placeholders (`[PERSON_7]`, `[PERSON 1]`, `PERSON_1`) | Only placeholders this call minted are restored, and only exact ones. Mangled ones stay masked: less useful, never a leak. | `test_unknown_or_mangled_placeholders_are_left_as_they_are` |
| A restored value that looks like a placeholder | Restore is one pass | `test_restore_is_one_pass` |
| One call's values appearing in another call's answer | No state between calls. Two sequential calls, and 40 threads making 50 calls each, all get their own values back. | `test_one_call_cannot_restore_another_calls_values`, `test_concurrent_calls_keep_their_own_values` |
| A zero-width space or full-width letters hiding a name | Text is normalised (NFKC, invisible format characters dropped) before detection | `test_a_name_split_by_an_invisible_character_after_a_title_is_still_masked` |
| The same phone written two ways becoming two placeholders | Phones and SSNs are compared by digits, country code removed | `test_the_same_value_gets_the_same_placeholder...` |
| Masking that breaks the task | Codes, request and document ids, amounts, dates, day counts and ordinary words are left intact (12 checked texts), and none of the 66 non-clinical documents has anything masked | `test_what_the_model_needs_is_neither_masked_nor_blocked`, `test_the_generated_corpus...` |
| A title followed by a sentence end ("the patient. Presenting") read as a name | The title rule takes a dot only after Mr, Mrs, Ms and Dr | `test_a_title_followed_by_an_ordinary_word_is_not_a_name` |
| Identifiers in logs or errors | Logs hold counts by kind or the kinds that blocked a call. Checked at DEBUG level for every value. | `test_logs_carry_counts_and_never_values`, `test_an_identifier_the_masker_misses_fails_closed...` |
| The server running without the proxy | The wiring is a function with its own test, because the server path otherwise runs only with a database | `test_the_server_puts_every_model_call_behind_the_proxy` |

## Measured on synthetic data

`python -m fde_lab.pii.evaluate`. Every number here is pinned by `tests/pii/test_masking_eval.py`.

**The generated corpus.** All 1,500 request notes, against the identifiers the generator wrote:

| Kind | Masked |
|---|---|
| Name | 1,500 of 1,500 |
| Member id | 1,500 of 1,500 |
| Phone | 1,500 of 1,500 |
| SSN | 146 of 146 |

No span was masked that the generator did not write, no note was blocked, and none of the 66
policy, memo, finance and runbook documents had anything masked or blocked.

That is too clean to mean much, and the reason is known: the roster holds every member and the
generator writes each identifier in one format. It proves the machinery, not the detectors. It
also cannot tell the two name detectors apart. Every note says "Patient <name>", so the title rule
alone, with an empty roster, also masks all 1,500 names.

**Hostile variants.** So I wrote 34 variants of one member's identifiers the ways people and other
systems write them, once, before seeing any result. One more was added later and is labelled
below, making 35. Each ends as masked (gone from what the model
sees), blocked (the residue check refused the call) or leaked (sent to the model).

| Kind | Masked | Blocked | Leaked |
|---|---|---|---|
| Name (14) | as written, lower case, upper case, line break, possessive, surname after a title, surname first, invisible character, invisible character after a title, off-roster name after a title | joined by a dot | bare surname, given name only, off-roster name with no title |
| Phone (9) | as written, brackets, dots, digits only, spaces and country code, with extension, full-width digits | | local number only (555-0180), spelled out |
| SSN (5) | as written, spaces, digits only | mixed separators | last four only |
| Member id (4) | as written | lower case, spaces | number only |
| Email (3) | as written, upper case | written out ("at") | |
| **Total (35)** | **23** | **5** | **7** |

What these numbers say and do not say:

- **Nothing written in a supported format leaks.** Every leak is a partial or unformatted
  identifier: one name, seven digits, the last four of an SSN, the bare member number. Whether a
  surname on its own identifies a patient depends on what else is in the prompt; here it usually
  sits next to a procedure and a region.
- **The residue check earns its place.** Five variants the detectors missed were blocked rather
  than sent.
- **The roster earns its place.** With an empty roster, 15 of the 35 variants leak instead of 7.
- **35 cases from one member is a small, hand-written set.** It shows which forms are handled. It
  is not a recall estimate for real notes.

## What the evaluation found, and what I changed after seeing it

The first run, on the 34 cases as written, gave 19 masked, 7 blocked and 8 leaked. I then changed
three things that affect the table, so it is no longer a blind result for those rows, and a fourth
that does not:

1. **A possessive defeated the roster.** The word pattern keeps apostrophes (for names like
   O'Brien), so "Nakamura's" was one word and never matched. The residue check, which ignores
   punctuation, blocked it. A blocked request is safe but useless, so the roster now strips a
   trailing "'s". This is the first time the residue check caught a detector bug.
2. **"Surname, Given" leaked.** It is the usual order in health records, so the roster now matches
   it with a comma.
3. **An invisible character after a title leaked.** The HTTP test, not the evaluation, found this.
   With a zero-width space inside the given name, the title rule masked "Ama" after "Patient" and
   left "ra Okafor". The residue check then saw only a single surname, which by design it does not
   flag, so the surname went to the model. The hostile case without a title had been blocked, which
   hid the problem. Text is now normalised before detection, not only in the residue check. I added
   this case to the set afterwards and labelled it as added.

4. **Overlapping detections left part of a name.** The mutation check found this one: making the
   shortest of two overlapping spans win instead of the longest broke no test. Looking for the
   input that would tell them apart showed that neither was safe. In
   "Amara Okafor.19@mail.acme.test" the email won and "Amara" went to the model. Overlapping spans
   are now merged into one, and tests pin that input and a span nested inside another. A third
   mutant, a merged span cut short, survived the first version of those tests. None of the evaluation's numbers changed.

The lesson from the third finding is a limit of the design, not only a bug: **partial masking can
leave something the residue check is blind to.** The residue check looks for whole identifiers. A
detector that masks half a name produces a single name, and single names are exactly what it lets
through.

## Tests and mutation check

120 new tests, all needing nothing but Python, so they run in both Python jobs. The default run is
now 376 tests. This day changes no database or identity code: the Keycloak and Postgres CI jobs
run unchanged, and they prove the earlier days still hold with this day's change to the API.

I broke the code in 31 ways and required the suite to catch each one: no neutralising, no
normalising, SSNs restored, a two-pass restore, the residue check ignored, the model shown the
unmasked prompt, no restore, no placeholder note, a new placeholder per occurrence, phones with
and without the country code treated as different, a residue digit threshold of ten, a
case-sensitive member id check, residue that respects punctuation between names, residue that
does not normalise or that counts placeholders, the possessive and surname-first rules removed, a
case-sensitive roster, a roster that ignores the gap between names, the title rule removed or
accepting a sentence end, overlapping spans not merged, a merged
span named after its shorter part or cut short, SSN separators that need not
agree, no bracketed area codes, normalising that keeps invisible characters, an API that does not
catch `PiiBlocked`, a server model with no proxy, and two mutations of the evaluation metric.
All 31 are caught. Three needed new tests first: two survived the first run, which led to the
overlap change above and a metric test, and one survived the second.

## Run it

```bash
pip install -e ".[dev]"
python -m fde_lab.pii.evaluate      # the tables above
pytest tests/pii -q
```

## What this does not do

- **Partial identifiers leak**, as measured: single names, off-roster names with no title, local
  phone numbers, spelled-out digits, the last four of an SSN, a bare member number.
- **Dates and addresses are not masked.** The notes hold no dates of birth or addresses. Dates of
  service are needed for the task. A deployment whose documents carry either needs detectors and a
  decision on what the model must see.
- **Quasi-identifiers are not addressed.** A rare diagnosis, a region and a provider together can
  point at one person with every identifier masked.
- **The model's output is not scanned.** A model that invents or recalls an identifier passes it
  to the reviewer. With the model shown only placeholders, it has none of this patient's values to
  recall.
- **Normalising rewrites the prompt slightly.** NFKC folds full-width forms, ligatures and similar
  characters, and invisible format characters are removed. A restored value is the normalised form.
- **The roster is itself sensitive.** The proxy holds every member's name. It must run inside the
  same trust boundary as the member directory.
- **The prompt before masking is still held in memory.** `Answer.prompt` keeps it for tests and
  audit, as on Day 4. It is never returned by the API or logged.
- **Day 4's database tests call the assistant without the proxy.** They test retrieval, and the
  proxy changes nothing about what is retrieved. The server wires it in, and its own test proves it.
- **How often a real model mangles placeholders is unmeasured.** The stand-in copies text exactly.
  Day 12 brings a local model.

## What is simulated

| In this lab | At a real customer |
|---|---|
| A roster built by the generator | Names from the member and staff directories, kept in sync as members join |
| Identifier formats the generator chose (`SYN-M-`, `+1-202-555-01xx`, 9xx SSNs) | The customer's own member id formats, and whatever formats faxes, scans and free text produce |
| 35 hand-written hostile variants | A labelled sample of real notes, reviewed under the customer's privacy rules |
| A stand-in model that copies a sentence | A model whose handling of placeholders has to be measured |
