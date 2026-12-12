# Day 9: an MCP server over a simulated legacy system

Acme's claims platform is about 15 years old and exposes SOAP (assumption A8 in
[discovery.md](discovery.md)). Day 8 took its nightly files. Day 9 gives the assistant live,
read-only questions to it, through a Model Context Protocol (MCP) server: three tools, each
limited to what the signed-in person may read. The rule for this module is that the model can
learn nothing through these tools that the person could not read for themselves, and can change
nothing on the platform at all.

**The platform is simulated** (`mcp/legacy.py`): a SOAP service I wrote, with field names,
codes, faults and a concurrency limit that I chose to be typical of a system of its age. Its
service account can read every record and can write, and it knows nothing of reviewers or
regions; that is the problem the MCP server exists to handle. The MCP server, the SOAP client,
the tools, the HTTP transport and the measurements are real, and the stand-in really runs over
HTTP on a socket. The numbers below describe how the code handles the platform I simulated, on
synthetic data, and nothing about Acme's real platform.

Day 8 said the assistant cannot query the platform. That stays true of the model: it never sees
the platform, only three tools that answer in their own terms. What Day 9 assumes is that Acme
grants one service account on the SOAP interface, which the four-week plan already asks for in
week 2. Whether that account can be made read-only on the platform side is a question for Acme.

## How a tool call moves

```mermaid
flowchart LR
  A["Assistant (MCP client)"] -- "POST /mcp with the user's token" --> T{"Origin, token (Day 2), Accept, protocol version, body size"}
  T -- "any fails" --> X["401, 403, 406, 400 or 413; nothing else runs"]
  T -- "pass" --> S["JSON-RPC: initialize, ping, tools/list, tools/call"]
  S --> G{"Tool visible to this role? Arguments match the closed schema?"}
  G -- "no" --> E["-32602, nothing sent to the platform, audited without the argument"]
  G -- "yes" --> C["SOAP client: read actions only, escaped values, at most 4 calls in flight"]
  C --> L["Claims platform (simulated SOAP)"]
  L --> P{"Parse strictly; decode codes and dates; refuse anything unknown"}
  P --> R{"Day 1 access rule on the region the platform reports"}
  R -- "may not read" --> N["not_found, the same answer as a request that does not exist"]
  R -- "may read" --> F["Allow-listed fields only; note masked with the Day 5 masker"]
  F --> A
```

## What was built

| Piece | File | Notes |
|---|---|---|
| The platform | `mcp/legacy.py` | Simulated. Three read operations (`GetPreAuth`, `GetMember`, `ListPreAuth`) and two writes (`UpdatePreAuthStatus`, `VoidPreAuth`). Returns the member's name, date of birth, SSN, phone and email inside every request. Dates as `YYYYMMDD`, an open end as `99991231`, amounts in zero-padded cents, short codes for status, urgency and region, names surname first in capitals. Serves at most 4 calls at a time and answers the rest with a `Server.Busy` fault. Lists in pages of 8. Basic authentication with one synthetic service account. |
| The SOAP client | `mcp/soap.py` | The only code that talks to the platform. Read actions only, refused before anything is sent. Every value XML-escaped. Responses over 1 MiB, with a document type declaration, unparseable, or answering another action are refused. At most 4 calls in flight. A busy fault or a failed connection is retried at most twice, with waits of 0.05 and 0.1 seconds, within a 5 second deadline. |
| The tools | `mcp/tools.py` | `get_preauth_request`, `check_member_coverage`, `list_open_requests`. Closed argument schemas, the Day 1 access rule, allow-lists of fields, strict decoding, the Day 5 masker on the note. |
| The protocol | `mcp/server.py` | MCP revision 2025-06-18 (and 2025-03-26) over JSON-RPC 2.0, written from the specification with the standard library. An audit entry per tool call. |
| The transport | `mcp/transport.py` | Streamable HTTP in its simplest form: one POST endpoint, JSON responses, the Day 2 token verifier on every request. |
| Negative control | `mcp/naive.py` | The MCP server a quick integration would write: one tool per platform operation, the writes included, no escaping, no scoping, the record returned as it comes. |
| Evaluation | `mcp/evaluate.py` | `python -m fde_lab.mcp.evaluate` prints every number below. |

## Design choices

- **Read-only, enforced in the one place that can send.** The platform's account can write and the
  platform will not stop it, so the SOAP client refuses any action outside its list of three
  reads before an envelope is built. No tool can name a write, and no argument can choose the
  action. The discovery plan calls for a read-only connection, and the approval workflow of Day 6,
  not the model, is where decisions are sent.
- **The caller is the token, never the message.** The transport verifies the bearer token with the
  Day 2 verifier on every request and hands the identity to the server as a parameter. No
  argument, header or message field can set or change it. Arguments with any key outside the
  tool's schema are refused, so `"region": "*"` in a call is an error, not a request.
- **The platform's answer decides the region, and the Day 1 rule decides access.** A request's
  region is read from the platform's record of the member, the same source Days 3 and 8 use, and
  passed to `can_read_request`. A record whose region code is unknown is refused for everyone,
  directors included.
- **Not found and not permitted are one answer.** As on Day 3, a caller cannot tell a request they
  may not read from one that does not exist: the replies are byte-for-byte equal, and a role that
  reads no requests gets the same "Unknown tool" error for a real tool as for an invented one.
- **Allow-lists, not deny-lists.** Each tool copies out named fields and decodes each one. A field
  the platform adds later is never shown, because nothing copies it. The member id is read to
  look up coverage and never leaves the function.
- **Fail closed on anything not understood.** An unknown status, urgency or region code, an
  impossible date, an amount with a sign or a decimal point, a missing field, or a record for
  another id refuses the whole answer with `legacy_response_invalid`. A half-decoded record is
  never returned.
- **Ask for less.** `check_member_coverage` asks the platform for the member only after the access
  check has passed, so a refused request never fetches a member's details at all.
- **Do not trust the filter you asked for.** `list_open_requests` asks the platform for one region
  and one open status at a time, never for closed cases, then drops any row outside what it asked
  for.
- **Protect the platform from us.** The client never has more than 4 calls in flight, the limit
  the stand-in serves. Every action is a read, so retrying a busy fault cannot apply anything
  twice.
- **The audit holds who, which tool, which request, the outcome and how many platform calls; never
  a rejected argument and never anything the platform returned.** A request id is logged only
  after it has passed its pattern, so a forged line or a hostile string never reaches the log.

## Traps, and how each is handled

| Trap | Handling | Test |
|---|---|---|
| The service account can write | The client refuses any action but the three reads, before the network | `TestOnlyReads` |
| A value that closes its XML element and opens another | Escaped; and the request id must match its pattern first | `TestEscaping`, `HOSTILE_ARGUMENTS` |
| `\d` matches full-width digits, `$` allows a trailing newline | Patterns use `[0-9]` and are matched whole | `test_hostile_arguments_never_reach_the_platform` |
| A JSON `true` passes as an integer (Python's `bool` is an `int`) | Exact type checks | `test_a_boolean_is_not_a_number` |
| An extra argument such as `region` or `as_user` | Closed schemas: refused | `HOSTILE_ARGUMENTS` |
| A reviewer asking about another region | `not_found`, identical to a missing request | `test_forbidden_and_missing_get_the_same_answer` |
| A role that reads no requests | Sees no tools; calling one is "Unknown tool" | `test_roles_that_never_read_a_request_see_no_tools` |
| The platform returns identifiers inside the record | Allow-listed fields; the note masked; an unclean note withheld | `TestWhatLeaves` |
| The platform adds a field | Never shown | `test_a_field_the_platform_adds_is_never_shown` |
| An unknown code, an impossible date, a signed or decimal amount, a missing field | The whole answer refused | `TestWhatLeaves` |
| The platform answers for another record | Refused | `test_a_value_it_cannot_decode_refuses_the_whole_answer`, `test_another_members_record_is_refused` |
| `99991231` as "no end date" | A valid date after every requested date, so no special case is needed (finding 5); coverage includes both end days | `TestCoverage` |
| The platform ignores the list filters | Rows outside them dropped | `test_a_region_filter_the_platform_ignores...`, `test_a_status_filter...` |
| A list that never says it has ended | Cut off after 50 pages | `test_a_list_that_never_ends_is_cut_off` |
| Entity expansion, external entities, a DTD | Refused; see finding 1 for what was measured first | `TestParsing` |
| An oversized answer | Refused before parsing | `test_an_oversized_answer_is_refused_before_parsing` |
| A busy or unreachable platform, or a gateway's error page in its place | Bounded retries within a deadline, then a tool error, not a crash | `TestRetries`, `test_the_platform_over_a_real_socket`, `test_a_gateway_error_over_a_real_socket_is_retried` |
| Many calls at once | At most 4 in flight | `TestCap`, `test_pressure` |
| A web page on another site posting to the server | Refused by `Origin` before the token is read | `test_another_sites_page_is_refused` |
| A forged, expired or misdirected token | 401, nothing runs | `TestIdentity` |
| A JSON-RPC batch, a `true` or `null` id, a notification that names a tool | Refused, or run as nothing | `TestFraming` |
| A hostile tool name or argument in the log | Never written | `TestAudit` |

## Measured on synthetic data

`python -m fde_lab.mcp.evaluate`. Every number here is pinned by `tests/mcp/test_evaluate.py`,
except the naive wrapper's pressure losses, which depend on thread timing.

**Access.** Every one of the 15 users in the dataset asked for every one of the 1,500 requests:
22,500 tool calls. Each answer was compared with the Day 1 oracle applied to the dataset itself.
0 disagreed.

| Role | Calls | Read | Refused as not found | Unknown tool |
|---|---|---|---|---|
| Reviewer (9) | 13,500 | 4,500 | 9,000 | 0 |
| Medical director (2) | 3,000 | 3,000 | 0 | 0 |
| Claims analyst (3) | 4,500 | 0 | 0 | 4,500 |
| Administrator (1) | 1,500 | 0 | 0 | 1,500 |

**Coverage.** A medical director asked `check_member_coverage` for all 1,500 requests. Every answer
equals the coverage computed from the dataset's own dates and plan: 57 members were not covered on
the requested date, 0 answers disagree. 3,000 platform calls, exactly 2 per request.

**Lists.** The 4 callers who may read requests (a reviewer in each region and a director) asked for
each status and for all, at limits of 1, 7 and 20: 48 lists, 448 rows, each list equal to the
platform's own state read directly. The 4 callers whose roles read nothing (a claims analyst in
each region and the administrator) were refused all 48 times.

**Identifiers.** Every answer above (7,500 request reads, 1,500 coverage answers, 48 lists) was
searched for the member's name (as the dataset holds it and surname first, as the platform does),
member id, SSN (with and without dashes), phone (three forms), email and date of birth (two forms).
0 found. Every note passed the Day 5 residue check after masking, and 0 were withheld. That is
not a measure of the masker: these notes come from the generator's templates, which Day 5 was
built and measured against. It shows the masker is wired in on this path. The masker's own recall
and misses are in [pii-guard.md](pii-guard.md).

**Hostile calls.** 28 calls written to break the argument checks (empty, padded, full-width,
lower-case, too long, XML, SQL and wildcard ids; numbers as strings, floats and booleans; extra
keys; closed statuses; the platform's write operations as tool names; near-miss tool names). All
28 refused with -32602. 0 platform calls, 0 writes, 0 audit entries carrying a request id, and 0
of the hostile strings in the audit.

**Pressure.** 40 calls at once, over real HTTP, to a platform that serves 4 at a time with 50
milliseconds per call. This server: 40 answered, 0 busy faults, at most 4 calls in flight. The
naive wrapper: 36 of the 40 lost to busy faults, the same in three runs on the build machine; the
first 4 to arrive were answered. Its peak of 5 counts the calls the platform refused as they
arrived. The naive count depends on thread timing, so the test pins only that it loses some.

**The naive wrapper.** The same requests through `naive.py` for a north reviewer: all 1,500
records returned, 985 of them outside the reviewer's region, and every one of the 1,500 answers
carried the member's name, member id, SSN, phone, email and date of birth. It offers the two write
operations as tools, and one call to `VoidPreAuth` voided a record.

## What the tests found, and what I changed after seeing results

1. **I measured the XML attack before defending against it.** This build's parser (expat 2.5.0
   in Python 3.11.7) already refuses an entity-expansion bomb (in 0.05 seconds), a quadratic
   blowup (in under 0.01 seconds) and an external entity. So no special parser was needed. The client still
   refuses any response with a document type declaration, because SOAP 1.1 forbids one in a
   message, and the tests of the three attacks pass whatever the parser's version.
2. **A region the platform has no code for crashed the list tool.** A hand-built identity for a
   reviewer in region `mars` raised a `KeyError` inside `list_open_requests`. I checked whether a
   token can produce one: it cannot, because the Day 2 role mapping refuses an unknown region. The
   first version also checked the region twice, in two ways, so no test could break one without
   the other. It now takes its regions from the Day 1 rule over the platform's known regions, once,
   and such a caller gets an empty list and `not_found`.
3. **The naive wrapper's first pressure run was too close to call.** With 20 milliseconds per call
   it peaked at 5 calls in flight and lost 10; on a slower machine it might lose none, and the
   comparison would prove nothing. I raised the stand-in's latency to 50 milliseconds before
   pinning anything. This server's numbers were the same at both.

4. **The client ignored the HTTP status.** A mutation that turned every error status into 200
   broke no test, because the client judged a response by its body alone. That hid a real gap: a
   gateway's error page (502 or 503 with HTML) in front of the platform would have been reported
   as an invalid answer and never retried. A status other than 200 now counts only with a SOAP
   fault; anything else is "unavailable" and retried like a failed connection.
5. **Three checks could not be told apart from code that was already there.** The argument check
   passed `re.ASCII` to patterns that only use `[0-9]` and `[A-Z]`; the coverage check treated `99991231`
   as "no end", which is also a valid date after every requested date; and the list tool dropped
   closed cases after asking only for open ones. A mutation of each survived because each changed
   nothing. I removed all three rather than keep code no test can hold in place.

6. **CI found that my pressure test measured the socket, not the platform.** The first push failed
   in both Python jobs on the naive wrapper's side of the pressure run: on Linux, Python's
   `ThreadingHTTPServer` listens with a backlog of 5, so most of the 40 simultaneous connections
   were reset before the stand-in saw them, and the naive wrapper's threads died on the reset
   without being counted. This server's side passed unchanged, since it never opens more than 4
   connections and retries a failed one. I gave the stand-in a listen backlog of 128, as a real
   server would have, and the naive count now records a connection error as a failure. Nothing
   pinned for this server changed. The naive wrapper's losses did: with the short queue, on macOS,
   it lost 16, 17 and 23 of 40 in three runs; with the longer queue it loses 36 every time. I have
   not measured why. The likely reason is that the short queue held some connections back, so
   fewer arrived together. The figure above is the new one.

## Tests and mutation check

232 new tests, all needing nothing but Python, so they run in both Python jobs. The default run is
now 1,144 tests. The whole evaluation runs in about 5 seconds, the pressure run over a real socket
included.

I broke the module in 88 ways and required `tests/mcp` to fail for each: the read-only rule, the
escaping, each of the response checks (size, declaration, envelope, one answer, the answer's name,
each fault, the HTTP status), the retry bound, the deadline, the growing wait, which failures are
retried, the cap and the slot given back, the per-thread count; each argument check (unknown key,
missing key, type, whole match, range both ends, allowed values, default); the access check, the
record's id, unknown codes, the tool list per role, the regions a caller may list; missing fields,
patterns, dates, amounts, cents, the residue check, the masking, a member id added to the answer;
the member's id, both coverage end days and the end itself, asking for the member before the
access check; the list's region, status and filter sent, the end of paging, the page bound, one
more than asked, `more`, the order; the JSON-RPC checks, version negotiation, the tool name echoed
or logged, a rejected argument logged, `isError`, the text content, the tool listing; each of the
transport's checks; five changes to the stand-in; and four to the evaluation's grading.

All 88 are caught, one of them by the run's five minute timeout (a slot never given back leaves
the next call waiting). The first run had 86 and 7 survivors. Three were the redundant code in
finding 5, removed. Four were missing tests and led to new ones: a body inside something other than
an envelope, the HTTP status (finding 4), a platform that says a list goes on when it has exactly
filled a page, and planted cases for the evaluation's list grading. The second run's one survivor,
not sending the status filter to the platform, changed no answer, because the tool drops other
statuses itself; it led to a test that the platform is asked only for open cases in the caller's
region, and that breakage was then caught. After each run every source file was byte for byte what
it was before.

## Run it

```bash
pip install -e ".[dev]"
python -m fde_lab.mcp.evaluate      # the numbers above, as JSON
pytest tests/mcp -q
```

## What this does not do

- **It has not been tried with a real MCP client.** No MCP SDK is installed in this lab and nothing
  could be downloaded, so the protocol is written from the specification and tested against my
  reading of it. Whether Claude Desktop, an SDK client or another host connects and calls the tools
  without change is unproven.
- **Only part of the Streamable HTTP transport.** No event stream, no sessions, no resumption. It
  does not serve OAuth protected resource metadata (RFC 9728), so a standard client cannot discover
  where to get a token; the token has to be supplied to the client another way.
- **The read-only rule is in my code.** A defect in the SOAP client, or the service account's
  password in the wrong hands, still reaches the platform's write operations. The real fix is a
  read-only account on the platform's side, which is a question for Acme. Day 6's question,
  whether the platform accepts an idempotency key on writes, is not answered here: this server
  sends no writes, and a stand-in cannot answer it for the real platform anyway.
- **The timing of a refusal was not measured.** A refused request and a missing one get the same
  bytes and each make one platform call, but whether their response times differ enough to tell
  them apart was not measured.
- **The audit is a list in memory.** It is not durable, not shipped anywhere and not reviewed.
  Keeping and watching it belongs with observability on Day 13.
- **The stand-in's habits are mine.** Its field names, codes, page size, limit of 4 and faults were
  chosen to be typical; a real platform has its own, found in week 2 at a customer. Request
  statuses are not in the generated data, so the stand-in draws one per request from a seeded
  stream.
- **No database or identity code changed today.** The transport uses the Day 2 verifier with
  tokens minted in the tests, not Keycloak. The Keycloak and Postgres CI jobs run unchanged and
  prove the earlier days still hold; they say nothing about this module.

## What is simulated

| In this lab | At a real customer |
|---|---|
| A SOAP service I wrote, on a local socket | The claims platform's own SOAP interface, its WSDL and its quirks |
| One service account in Basic authentication, with a synthetic password | Whatever account and authentication Acme grants, ideally read-only on the platform's side |
| A limit of 4 calls in flight and a `Server.Busy` fault | The platform's real limits, found by asking and by measuring in week 2 |
| A seeded status for each request | The platform's workflow state |
| Tokens minted in the tests | Tokens from Acme's identity provider, as proved for Keycloak on Day 2 |
