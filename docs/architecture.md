# Target architecture

This is the design the fifteen days build toward. Only the components marked **built** exist
today. The rest of each row says what is missing.

## Trust boundaries

```mermaid
flowchart LR
  subgraph NET["Customer network, no public egress"]
    IDP["Customer identity provider"]
    subgraph K8S["Kubernetes cluster"]
      GW["Auth bridge and API"]
      SVC["Pre-auth service"]
      RET["Retrieval with access control"]
      PII["PII guardrail proxy"]
      LLM["Local model"]
      WF["Approval workflow"]
      MCP["MCP server"]
      OBS["Telemetry and audit log"]
    end
    LEG["Legacy claims system"]
    SCAN["Scanned documents"]
  end
  USER["Reviewer"] --> GW
  GW --> IDP
  GW --> SVC
  SVC --> RET
  SVC --> PII
  PII --> LLM
  SVC --> WF
  SVC --> MCP
  MCP --> LEG
  SCAN --> RET
  SVC --> OBS
```

## One request

```mermaid
sequenceDiagram
  participant R as Reviewer
  participant G as Auth bridge
  participant S as Pre-auth service
  participant V as Retrieval
  participant P as PII proxy
  participant M as Local model
  participant W as Approval workflow
  R->>G: request with OIDC token
  G->>S: identity, role and tenant
  S->>V: query with caller identity
  V-->>S: authorized evidence only
  S->>P: prompt with evidence
  P->>M: masked prompt
  M-->>P: draft route
  P-->>S: restored response
  S->>W: recommendation, if cost is above the threshold
  W-->>R: approval request
  R->>W: approve or reject
```

## Components and the day that builds them

| Component | What it does | Status |
|---|---|---|
| Synthetic customer data and gold rules | Seeded generator, routing rules, access-control oracle | **Built (Day 1)** |
| Auth bridge | Validates OIDC tokens and maps groups to roles, see [auth.md](auth.md) | **Built (Day 2)** |
| Tenant isolation | Row-level security per tenant and role, see [tenant-isolation.md](tenant-isolation.md) | **Built (Day 3)** |
| Retrieval with access control | The access filter runs inside the query, so unauthorized text never reaches the model, see [retrieval.md](retrieval.md) | **Built (Day 4)** |
| PII guardrail proxy | Masks identifiers before a model call and restores them after, see [pii-guard.md](pii-guard.md) | **Built (Day 5)** |
| Approval workflow | Durable workflow that waits for a human at or above the cost threshold, see [approval.md](approval.md) | **Built (Day 6)** |
| Document extraction | Field extraction from simulated noisy scans, with cross-checks and a person for anything it cannot vouch for, see [extraction.md](extraction.md) | **Built (Day 7)** |
| Hybrid store and ETL | Nightly extracts from the simulated claims platform into a relational side and a separate vector side, with reconciliation between them, see [etl.md](etl.md) | **Built (Day 8)** |
| MCP server | Read-only tools over the simulated legacy claims platform, scoped to what the signed-in user may read, see [mcp.md](mcp.md) | **Built (Day 9)** |
| Packaging | One-command install onto one host: candidate check, swap, rollback, a worker on a schedule, see [deploy.md](deploy.md). A cluster is not built (see its limits) | **Built (Day 10)** |
| Air-gapped install | An offline bundle installed with the standard library alone, and an in-process egress guard; CI proves the install with no network, see [airgap.md](airgap.md). No images (see its limits) | **Built (Day 11)** |
| Local inference | A 4-bit quantized model on loopback reads the masked note; code checks its answers and applies the rules, see [inference.md](inference.md). Not wired into the deployment (see its limits) | **Built (Day 12)** |
| Observability | Health per tenant from the workflow's records and telemetry, usage, cost and time saved with assumptions kept apart, see [observability.md](observability.md). Nobody is notified (see its limits) | **Built (Day 13)** |
| Evaluation | Twenty customer-like notes, a judge and its test. No shadow mode or trajectory grading | Day 14, without hand labels |
| Handoff | A runbook whose commands are run by a chaos test, and a read-only operations page, see [handoff.md](handoff.md). No backup of the approvals file (see what is not handed over) | **Built (Day 15)** |

## Why access control lives in the retrieval query

A model that is shown a document can leak it, through a crafted prompt or through logs. So the
model is never the filter. Authorization is applied when evidence is retrieved, and the Day 4 test
asserts that a restricted document's canary string never appears in the prompt built for an
unauthorized user.
