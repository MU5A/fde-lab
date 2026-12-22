# Day 8: ETL into a hybrid store

Acme's claims platform is the system of record for pre-authorization requests, and the assistant
cannot query it. What it can do, like most systems of its age, is write a file every night with
the day's changes. Day 8 loads those files into a hybrid store: a relational side that holds the
records, and a vector side that the assistant searches. The rule for this module is that the
store never holds something the platform did not say, and never shows a reviewer a record they
may not read, whatever happens to the files on the way.

**Three parts are simulated.** The platform and its history of changes (`source.py`), the
transfer job's faults (`channel.py`) and the embedding (`embed.py`, a feature-hashed bag of words
and trigrams, not a language model). The loader, the two stores, the sync between them, the
reconciliation, the search and the measurements are real. The numbers below describe how the code
handles the faults I simulated, on synthetic data, and nothing about how often those faults happen
at a customer.

## How a file moves

```mermaid
flowchart LR
  F["Nightly file from the platform (simulated)"] --> C{"File checks: name, bytes not seen, UTF-8, CSV, header, trailer, control totals"}
  C -- "any fails" --> X["Refused whole, nothing written, reason recorded"]
  C -- "all pass" --> R{"Row checks"}
  R -- "bad row" --> Q["Quarantine: reason code, request id, version"]
  R -- "good row" --> V{"Newer than the stored version?"}
  V -- "yes" --> W["Relational side: record and change-log row, one transaction"]
  V -- "no" --> S["Counted as stale, nothing written"]
  W --> I["Sync: mask the note, embed, write the vector and the cursor in one transaction"]
  I --> E["Vector side"]
  E --> H["Hybrid search: access filter in the query, then a second check against the relational side"]
```

## What was built

| Piece | File | Notes |
|---|---|---|
| The platform | `etl/source.py` | Simulated. Night 1 carries 1,300 requests. Each of the next 10 nights brings 20 new requests, 4 withdrawals and 40 updates: status changes, corrected amounts, addenda to the note, and moves to another region's queue. Updates are drawn with replacement, so a record can change twice in one night. A file holds one row per change, in no guaranteed order, and a trailer with the row count and the sum of the amounts. |
| The transfer job | `etl/channel.py` | Simulated. A fixed schedule of faults over the same 11 files: one delivered twice, six bad rows, two pairs out of order, one cut off and sent again, one with a byte-order mark and Windows line endings, one with a renamed column and sent again. |
| The loader | `etl/load.py` | File checks, row checks, per-record versions, quarantine. One transaction per file. |
| The stores | `etl/store.py` | Two SQLite databases. The relational side has records, a change log, a ledger of loaded files, refusals and quarantine. The vector side has one row per live record and a cursor. |
| The sync | `etl/index.py` | Follows the change log after the cursor. Masks the note with the Day 5 masker, refuses to store anything the Day 5 residue check flags, and commits vectors and cursor together. |
| Reconciliation | `etl/reconcile.py` | Compares the two sides record by record and names thirteen kinds of disagreement. `repair` rebuilds vectors from the relational side. |
| Search | `etl/search.py` | Region, procedure and status filters in the same SQL query as the similarity ranking, then a second check of every hit against the relational side. |
| Negative control | `etl/naive.py` | A first-version loader without the checks, run over the same deliveries. |
| Crash drill | `etl/drill.py` | Kills a real load or sync process with SIGKILL at a named point and restarts it. |
| Evaluation | `etl/evaluate.py` | `python -m fde_lab.etl.evaluate` prints every number below. |

## Design choices

- **Two databases, not one.** At a customer the vector index is usually its own service, so no
  transaction can span both sides. One SQLite connection can attach both files, which invites
  writing both sides in one transaction; that would hide the problem this module exists to handle,
  and in WAL mode SQLite does not make such a transaction atomic across the files anyway. The
  relational side is the store of record; the vector side is derived from it and checked
  against it.
- **A version per record, not an order of files.** A row is applied only when its version is
  newer than the stored one. Files can then arrive in any order, or twice, and end in the same
  state, and a withdrawal keeps its version, so an older row that arrives late cannot bring a
  withdrawn request back.
- **A file is refused whole or loaded whole.** A file that fails a file-level check writes only its
  refusal, so the sender can put it right and send it again. A file that passes is applied in one
  transaction, so a crash leaves all of it or none.
- **The sender's control totals are checked, not trusted to be there.** A cut-off file loses its
  trailer; a lost or added row changes the count; a changed amount changes the sum.
- **Bad rows are quarantined with codes, never values,** as the Day 5 and Day 7 reasons are. The
  request id and version are kept when they can be read, so the record can be found.
- **A record known to be behind the source is withheld from search.** When a newer version of a
  record reaches the loader and is quarantined, the copy in the store is known to be out of date,
  and the change it missed may have been a move to another region. See finding 3.
- **The vector side holds masked text only.** The note is masked with the Day 5 masker before it
  is embedded or stored. A record whose masked note still fails the Day 5 residue check gets no
  vector and is listed as held for a person. The vector side is often a less protected service,
  and text can be recovered from embeddings, so identifiers stay on the relational side, behind
  the access rules of Days 2 and 3.
- **The access filter is in the query, and checked again after it.** The Day 4 lesson: filtering
  after ranking returns fewer results, and its scores can depend on rows the caller cannot see.
  The second check uses the relational side's region and the Day 1 access oracle, so a vector
  whose metadata is wrong cannot show a record to the wrong region.

## Traps, and how each is handled

| Trap | Handling | Test |
|---|---|---|
| A file delivered twice | The ledger knows its bytes; nothing changes | `test_a_file_delivered_twice_changes_nothing` |
| Files out of order | Per-record versions; any order ends in the same state | `test_any_order_of_files_ends_in_the_same_state` |
| Two changes to one record in one file, newer first | Applied in version order | `test_two_rows_for_one_record_in_one_file_apply_in_version_order` |
| An older row after a withdrawal | The withdrawal keeps its version; the row is stale | `test_a_withdrawal_is_not_undone_by_an_older_row...` |
| The same version with other content | Quarantined as a conflict, never overwritten | `test_the_same_version_with_other_content_is_quarantined` |
| A file cut off at any byte | Refused, nothing written; sampled every 37 bytes and at every line end | `test_every_cut_of_a_file_is_refused_and_writes_nothing` |
| A lost row, an added row, a changed amount | Control totals | `TestWholeFileRefusals` |
| A renamed, reordered, padded or extra column | Refused: the header must equal the contract | `test_a_header_off_the_contract` |
| A row with the wrong number of columns | Refused whole: the file's structure is broken | `test_a_row_with_the_wrong_number_of_columns` |
| A byte-order mark and Windows line endings | Loaded, the same records as the plain file | `test_a_byte_order_mark_and_crlf_load_the_same_records` |
| Full-width digits in a name, id, version or amount | Refused. See finding 1. | `test_a_name_off_the_pattern`, `TestRowChecks` |
| A file renamed to another night | The trailer's sequence must match the name | `test_a_file_renamed_to_another_night` |
| A night's file with other bytes after it loaded | Refused as a reused sequence | `test_the_same_night_with_other_bytes_after_it_loaded` |
| A night that never arrives | Named by the reconciliation | `test_a_missing_night_and_a_lagging_index_are_named` |
| A kill during a load or a sync | One transaction each; the restart finds nothing to repair | `test_drill.py` |
| The vector side behind, stale, orphaned, drifted, from another embedder, edited | Named by the reconciliation, and rebuilt by the repair | `test_reconcile.py` |
| An identifier in a note that the masker misses | Held, never stored | `test_a_note_that_masking_cannot_clean_is_held...` |
| A vector whose region was changed by hand | Withheld by the second check | `test_a_vector_whose_region_was_changed_by_hand` |
| A region move that has not reached the vector side yet | Withheld as stale until the sync | `test_a_move_to_another_region_before_the_sync` |
| SQL, formulas or control characters in a note, a query or a filter | Bound parameters only; stored and matched as text | `test_text_that_looks_like_a_formula...`, `test_hostile_query_text_changes_nothing` |
| A role that never reads a request | Refused before any query | `test_roles_that_never_read_a_request_get_nothing` |

## Measured on synthetic data

`python -m fde_lab.etl.evaluate`. Every number here is pinned by `tests/etl/test_evaluate.py`.
The platform's state after night 11 is "the source": 1,500 requests, 1,460 live and 40 withdrawn.

**In order.** 11 files, all loaded, 1,940 rows applied, no row stale or quarantined. Every record
equals the source in every field and version, the vector side has one vector for each of the
1,460 live records, and the reconciliation finds nothing.

**Through the faulty channel.** 14 deliveries of the same 11 files:

| Delivery | Outcome |
|---|---|
| Night 3, a second time | Already loaded, nothing changed |
| Night 4, six bad rows | Loaded: 58 rows applied, 6 quarantined (an impossible date, an unknown member, a malformed request id, an unknown region, a negative amount, an unknown status) |
| Night 6 before night 5 | Both loaded; 1 row of night 5 was stale, because night 6 had already changed that record |
| Night 7, cut off | Refused as malformed CSV, nothing written; the full file loaded after night 8 |
| Night 9, byte-order mark and CRLF | Loaded |
| Night 10, renamed column | Refused as a schema mismatch; the corrected file loaded after night 11, with 3 rows stale |

At the end, 1,498 of 1,500 records equal the source. The other two are both named by the
reconciliation as behind the source, and each has a quarantined row:

- `SYN-R-000228` missed a move from north to central, in a row with the date 2026-02-30.
- `SYN-R-001357` never arrived: its only row had the region `nort`.

Four of the six bad rows were put right without anyone acting, because the platform changed
those records again on a later night and sent a whole new row. The row with the malformed id
was one of them; had it not been, nothing in the store could have named the record it belonged to.

**The negative control.** The naive loader in `naive.py`, over the same deliveries:

| | Naive, in order | Naive, faulty | This loader, faulty |
|---|---|---|---|
| Live records with a wrong field | 6 | 12 | 2 (both named) |
| Withdrawn requests present again | 1 | 1 | 0 |
| A record that does not exist at the source | 0 | 1 (`SYN-R-12`) | 0 |
| Records in the wrong region | 2 | 4 | 1 (withheld from search) |
| Most records with a blank field at any point | 0 | 59 | none: that file was refused |

The naive loader is wrong even when every file arrives once and on time: six records changed
twice in one night, and their rows were applied in file order rather than version order, and one
request created and withdrawn on the same night came back. With faults, older files overwrote
newer rows, and the bad rows were loaded as they were. After the renamed-column file, 59 records
had no amount, and 56 still had none until the corrected file arrived two deliveries later. The
resend put that right, so it does not show in the final state; it shows only in the count taken
after each delivery.

**Search.** Each of the 11 users who may read requests (9 reviewers and 2 medical directors) asked
13 questions with k = 10, against the store after each run: 1,430 hits in both runs, and no hit
the source says that user may not read now, or that is withdrawn. Analysts and the administrator
get nothing, as on Day 1. This audit is weak for the one case that matters: it never happened to
reach `SYN-R-000228`. So the evaluation also searches for each wrong-region record by its own text,
as every user the source says may not read it. With the behind-the-source rule: 0 of them find it.
Without it (measured by removing the rule and running the evaluation): 3, the three north
reviewers.

**The crash drill.** Three nights loaded and synced, each step in its own process, with a SIGKILL
during night 2 and a restart:

| Killed at | Order | Found by the reconciliation | Left after repair |
|---|---|---|---|
| Load, before commit | Correct | Nothing | Nothing |
| Sync, before commit | Correct | Nothing | Nothing |
| Sync, before commit | Cursor first | 57 records | Nothing |
| Sync, between cursor and vectors | Cursor first | 57 records | Nothing |

57 is exactly the set of records night 2 changed and night 3 did not touch again, computed from
the history, not counted from the result. The cursor-first order is in the code only so the drill
can show what it loses; the sync never uses it.

## What the tests found, and what I changed after seeing results

1. **Full-width digits passed as digits.** A hostile test named a file `ACME_PREAUTH_0000２.csv`
   and it loaded as night 2: in Python, `\d` matches any Unicode digit and `int()` accepts it.
   Every pattern in the loader is now ASCII-only, with tests for names, ids, versions and amounts.
2. **A row with the wrong number of columns was first quarantined alone.** A test of it found the
   file refused anyway, by the control totals, because the short row's amount could not be
   summed. I made the rule explicit: a row of the wrong width refuses the whole file, since a
   broken structure means no row can be trusted to hold what its column says. This changed after
   the first evaluation run; no measured number moved.
3. **The behind-the-source rule came after the first faulty run.** That run had 2 records that
   differ from the source, both named by quarantine, and one of them in the wrong region. I
   measured that 3 reviewers who may not read it found it by searching, then added the rule: a
   record with a newer version in quarantine is withheld from search and named by the
   reconciliation. No other number changed.
4. **My guess in the drill test was wrong.** I first wrote 59 records for the cursor-first kill;
   the drill found 57. The test now computes the expected set from the history, and it matches
   exactly.

## Tests and mutation check

174 new tests, all needing nothing but Python, so they run in both Python jobs. The default run is
now 912 tests. The whole evaluation runs in about 6 seconds. This day changes no database or
identity code: the Keycloak and Postgres CI jobs run unchanged and prove the earlier days still
hold.

I broke the module in 83 ways and required `tests/etl` to fail for each: every file-level check
removed or loosened in turn (ASCII-only patterns, the byte-order mark, strict CSV, the header, the
trailer marker, its place and its sequence, the row width, the row count, the amount sum, the
unverifiable amount, the ledger of loaded files, a reused sequence), versions compared off by one,
a conflict accepted, rows applied in file order or newest first, the change log not written, a
withdrawal stored as live, each of the 13 row checks, a malformed id kept in quarantine, the
residue check and the masking removed, a withdrawal that leaves its vector, a held record never
cleared, the cursor never moved, region, status or version not updated, the wrong text embedded,
each of the reconciliation's checks and the repair of an orphan, the search's region, procedure
and status filters, the role check, the bound on k, the ranking order and each of the four
second checks, the embedding's normalisation, hashing and trigrams, the history's shuffle and
repeats, the channel's order and cut, the naive loader's encoding, and four changes to the
evaluation's grading.

All 83 are caught. 10 survived the first run and 2 did not apply because my patterns were wrong;
each survivor was a missing test, not a bug, and led to a new one: full-width digits after an
ASCII first digit in a version or amount, a trailer with another marker, a lost withdrawal row
(only the row count can see it, since a withdrawal has no amount), a date in the basic format
`20260706` (which `date.fromisoformat` accepts), a vector blob of the wrong length (named, not a
crash), what the trigrams contribute, and three planted cases for the evaluation's grading, which
the measured data never trips. After the run every source file was byte-for-byte what it was
before it.

## Run it

```bash
pip install -e ".[dev]"
python -m fde_lab.etl.evaluate      # the numbers above, as JSON
pytest tests/etl -q
```

## What this does not do

- **It has not read a file from a real platform.** The format, the faults and their schedule are
  mine. A real extract has its own encoding, quoting and trailer conventions, and its own ways of
  failing; the first week at a customer is spent learning them.
- **It does not catch a wrong value that passes every check.** A corrected amount that is still a
  positive integer, a note edited to say something else, or a region moved by mistake at the
  source all load as the source says. The store matches the platform; it does not second-guess it.
- **A quarantined row waits for a person.** There is no queue screen and no way yet to replay a
  row after it is corrected. A row whose request id cannot be read cannot even name its record.
- **The embedding is not a language model.** Scores measure shared words and spellings. Whether
  hybrid search helps reviewers find similar cases needs a real model (Day 12) and an evaluation
  on customer-like questions, which no day has done.
- **The search is a full scan.** Similarity is computed for every row that passes the filters:
  about 17 milliseconds for a medical director over all 1,460 vectors on the build machine. A real
  vector database would use an approximate index, and an approximate index can miss rows that a
  filter leaves few of.
- **Nothing in the server serves this yet.** The loader, sync and search are a library with tests
  and an evaluation. Running them on a schedule belongs with the deployment on Day 10.
- **No database or identity code changed today.** The relational side here is SQLite, not the
  Postgres schema of Day 3 with its row-level security. The Keycloak and Postgres CI jobs run
  unchanged and prove the earlier days still hold; they say nothing about this module.

## What is simulated

| In this lab | At a real customer |
|---|---|
| A history of 11 nights generated from the synthetic requests | The claims platform's change extract |
| A CSV with a header, one row per change and a trailer I designed | The platform's own format, often fixed width, with its own control record |
| A fixed schedule of transfer faults | Whatever the transfer job does |
| SQLite for the relational side | Postgres, under the row-level security of Day 3 |
| SQLite for the vector side, with a full scan | A vector database or pgvector, with an approximate index |
| A feature-hashed bag of words and trigrams | An embedding model, run inside the customer's network |
| A region per request that moves when the member moves | However Acme assigns requests to review queues |
