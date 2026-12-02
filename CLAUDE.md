# Coalition Grant App

(Repurposed in place from "Blaq Blob" / South St. Petersburg Infrastructure Intelligence — DECISIONS #158. That tool's crawlers, Granicus transcription pipeline, and civic-records corpus were dropped; its grounded-RAG core, upload path, and AWS deploy were kept.)

A multi-tenant fundraising platform for nonprofits, offered as a subscription (DECISIONS #165). Each organization is an isolated tenant with its own logins, documents, application history and funder relationships. The Florida coalition, administered by the Florida Food Policy Council (FLFPC; Erica Hall, initial admin lead), is the first customer, and its requirements still bind. It uses each organization's authorized documents to discover funding opportunities, assess fit, draft application fields one at a time with cited sources, route drafts through separate writer → partner → reviewer → approver steps, and track submissions and award obligations. This is a real operational tool that has to outlast any one person's day-to-day involvement, so whoever inherits it can run it without a live walkthrough (DECISIONS #136).

The requirements source is the "Coalition Grant App — Requirements Questionnaire" (Oct. 6, 2026, Erica's completed draft). Items it marks "Proposed" or "Confirm" are not settled requirements. Don't build on them as if they were; record the working assumption in DECISIONS.md.

## Workflow

Entry point for any build, review, or design-decision task: invoke the `cba-rag` orchestrator agent. It discovers conventions here, delegates to specialists — `rag-pipeline`, `api-layer`, `deploy-infra` for building; `rag-review`, `api-review`, `deploy-review` for adversarial review — synthesizes their output, and owns `DECISIONS.md`.

`.claude/rules/secrets.md` governs any command that touches `.env` or another file carrying a live credential — binding on every specialist and on direct shell commands in this session alike (see DECISIONS #131, #135).

Every non-trivial design decision gets a numbered `DECISIONS.md` entry before or immediately after it's made, never batched at the end.

## Precedence

`CLAUDE.md` (this file) > `.claude/rules/<domain>.md` (project) > specialist agent judgment > general best practice.

## Stack

- Python 3.12, FastAPI, minimal web UI
- PostgreSQL + pgvector (embeddings/retrieval)
- Docker + docker-compose (local), AWS Fargate/ECS + RDS (deploy)
- Embedding/LLM provider: **OpenAI** (`text-embedding-3-small`, `gpt-4o-mini`) — DECISIONS #13. The API does not train on submitted data by default; questionnaire 8.5 still requires checking each funder's and partner's terms before their documents are processed.
- Auth: **AWS Cognito** with MFA (authenticator app / passkeys) — DECISIONS #158. API-side token checks, the `users` table, tenancy, invitations and the bootstrap tool are built (Phase B, #164-#175). Browser sign-in (B5) is waiting on HTTPS (#162).

## Phases (DECISIONS #158)

- **A** — Strip the civic-records tool down to its reusable core. ← done in #158
- **B** — Cognito auth + MFA, organizations, users, roles, invitations, consented support access, audit. ← built and tested (#164-#175), not yet deployed; B5 browser login is blocked on HTTPS. Time-limited per-application assignments moved to D (#166).
- **C** — Per-organization document vault; retrieval isolated per org (no cross-org leaks through search, exports, or AI answers).
- **D** — Opportunities, master-spreadsheet import/export, applications (LOI ↔ full), fields with word/char limits.
- **E** — Field-by-field cited drafting, review/approval chain, comments, version history, audit log.
- **F** — Readiness checks, Word/package export, deadline reminders.

The detailed design plan is kept locally, not committed.

## Hard constraints (do not relitigate without a new DECISIONS.md entry)

- No Kubernetes, no Terraform/IaC this cycle (DECISIONS #2).
- One AWS deploy target (Fargate) (DECISIONS #1).
- **No real partner documents on any deployed instance until Phase C is deployed there, and that instance has HTTPS on a stable hostname (DECISIONS #162).** Phase C (#181-#190) scopes the vault per org: every vault route is `/orgs/{org_id}/...` and needs that org's `org_admin` (`app/api/org_scope.py`); Postgres row-level security on `documents`/`chunks` enforces the same rule a second time; retrieval ranks one org's rows only; and the cross-org leak tests (`tests/api/test_vault_leaks.py`, #186) pass. Passing tests on a branch is not the same as deployed: the live instance still runs the Phase A build (see below), where `/query` needs no sign-in at all (sign-in on every route is Phase B, #169, also not deployed) and searches every document in the shared corpus; and when the AWS account is active (#180), it is plain http on a changing IP that Cognito won't redirect to. Until both gates are met, test data only, never EINs, financials, or banking details.
- **The app prepares; the org acts.** It never submits applications and never emails funders on an org's behalf. It drafts, packages, reminds and gives copy-ready answers (questionnaire 7.1, #165). System notifications to the app's own users (deadlines, assignments) are allowed (#159).
- **Every org is a tenant like any other.** No special-casing FLFPC in code. Private data carries `org_id`. Data shared across tenants comes from public sources only (#165).
- **"Learning" is per-org memory, never model training** on client data (questionnaire 8.5, #165).
- **The app never stores funder-portal passwords, recovery codes, or MFA secrets**, and credentials are never available to the AI drafting process (questionnaire 9.3, 9.4).
- **Generated text never invents** achievements, metrics, partner commitments, or future funding. Every factual claim traces to a cited, authorized source; anything without a source gets flagged instead of written (questionnaire 5.4).
- A writer can never approve their own application (questionnaire 2.1).
- Every retrieval/generation path must be explainable in plain language to a non-engineer successor — no undocumented magic.

## Ongoing-operation notes

- Fargate/RDS run 24/7 at real (if small) cost; OpenAI usage scales with drafting volume (working assumption: 5–10 applications/month, questionnaire 3.1).
- The live RDS still holds the old civic-records corpus and the orphaned `crawl_runs` / `granicus_transcription_jobs` tables, and the deployed API still runs the Phase A build (image `1c3a804`, task definition `:7`, #161/#167), whose schema stops at migration 0003. The Phase B release is not deployed; follow `infra/DEPLOY_RUNBOOK.md`, and note that once migration 0004 or later is applied the `:7` build can no longer start (it refuses a database newer than itself).
- Phase C adds migrations 0007 (org-scoped `documents`/`chunks`), 0008 (row-level security on both), 0009 (index on `chunks.org_id` for exact per-org retrieval, #184), 0010 (a chunk's document must be in the chunk's own org, #190) and 0011 (`chunks`' key is `(org_id, chunk_id)`, #192). **0007 refuses to run if `document_uploads` or `chunks` hold any row** (#188): those rows predate orgs, and deciding what happens to them is Amber's call. Check `infra/run_migration.sh report` before migrating; the runbook's Phase C note has the steps.
- The static UI (`app/api/static/app.js`) still calls the pre-Phase C paths (`/query`, `/documents/upload`) and has no sign-in, so it can't upload or search against a Phase C build. Deferred on purpose: the backend comes first.
