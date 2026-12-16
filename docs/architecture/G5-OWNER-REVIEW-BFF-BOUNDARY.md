## 30/11/2026 — Completion of the private unsigned-review workflow (NOT activated)

New verified, disabled-by-default steps close a functional gap in the
owner review: beyond the 77 financial source records and 48 physical bindings,
the Product UI can now explicitly record **tenant identity, semantic agent
version, technical preparer, authenticated reviewer, and 64-digit canonical
context fingerprint**. The backend pins tenant and reviewer to server-controlled
configuration and the real actor ID, refuses preparer==reviewer, and
validates state via existing provenance/contract checks.

After ALL records, destinations, physical bindings and identifiers are
reviewed, the owner can explicitly request a one-time **UNSIGNED** export.
Only two fixed 0600 local files are created; the operation locks the private
session, checks optimistic revision and writes the same two-phase audit
receipt. Files remain private on the VPS, are never returned to the
browser, and further edits are blocked after export. Neither approval
signature, model context activation, financial SELECT nor n8n publishing
is available via this API. Financial signoff and canonical-context
compilation remain **separate**.

The TTY disallows editing a session once the BFF audit journal exists,
preventing untracked cross-channel overwrite (TTY status remains
read-only; TTY edit and export are forbidden after web audit starts). The standalone private ASGI ingress now accepts the new
`export-unsigned` POST route and `identity` item kind. The backend
independently pins both tenant AND allowed actor. Production use still
requires a separate secure TLS/private ingress and explicit rollout.

**Real-source read-only evidence, on VPS 30/11/2026:**
sealed G5 version verified, 77/77 source rows and 48 P3 references;
ASGI GET status and single real financial/physical entries HTTP 200;
another tenant HTTP 403; no session file created, no source content
printed to GitHub or assistant, no business decisions made. This is
genuine PRIVATE READ behavior, *not* an active Product integration,
sign-off, live Gemini parity or approved finance execution.

Do not merge the two draft PRs or enable the feature without the
operator's explicit human gates. OFFICIAL=n8n; SHADOW=LangGraph;
`LANGGRAPH_ALLOW_REAL_SQL_EXECUTION=false`.

---

## 14/11/2026 — ASGI transport contract implemented, NOT mounted or deployed

A companion transport adapter now exists at
`scripts/operations/g5_owner_review_asgi.py`. It accepts only HTTPS
ASGI scopes with the exact three Product-BFF review paths and methods.
It rejects unexpected origin/cookie/forwarded headers, duplicate
Authorization or tenant headers, arbitrary path/query/SQL fields, GET bodies,
non-JSON POSTs, bodies larger than 8KiB and responses larger than 400KiB.
It passes a product-supplied authenticated actor ID, separate bearer and
tenant pin to the already independent review service; no bare browser
connection is trusted. Every response is no-store and no source values
appear in logs. Its constructor accepts the disabled-by-default
`ReviewConfig`, never reads arbitrary env paths or creates network sockets.

The interface and BFF calls were added in the **separate existing Product**
PR #44 (`leandrosilveiradepaula/Agente-Financeiro`) and are also disabled
by default. The backend adapter is tested with ASGI request/response events
but is NOT registered in the Shadow runtime/router, no server is listening
on its routes, and no credentials/deployment permissions were changed.
Before real use it must be mounted in a separately secured private service
and undergo full authentication, tenant and audit acceptance tests with the
operator's authorization. Neither the Product CI nor this mock ASGI test
proves live HTTP reachability.

The existing owner TTY and secure 0600/0700 originals remain available.
The 77 financial rows and 48 physical references are still entirely
unapproved, with no real SQL execution. No numeric parity / second real
tenant is claimed.

---

# Review G5/P3 via existing Product BFF — disabled-by-default contract

**Phase: code contract tested, NOT deployed or exposed.** This is not another
application or an alternative authentication system. Next.js remains responsible
for login, RBAC, session policies, approval history and auditing; LangGraph
retains versioned financial semantics and read/commit validation. n8n remains
the operational orchestrator and official SQL engine during Shadow.

## Why this boundary exists

The original G5 corpus contains 77 source rows, and P3 has 137 physical metadata
rows covering 48 source references. The owner holds final project authority.
The private TTY works on the VPS, but the assistant's safe audited VPS connector
cannot supply /dev/tty input. The contract below creates a path for an
authenticated Product page to display source context and submit **explicit**
owner decisions without requiring an SSH session.

## Implemented and tested in LangGraph

`scripts/operations/g5_owner_review_http_contract.py` is a pure, unmounted
Python handler: no server bind, socket, DNS, deployment or port is created.
The `ReviewConfig.enabled` flag defaults to **False**; when false, all
operations return a safe 404 without opening the private G5 packet.

An eventual Product-only BFF adapter must enforce the existing logged-in
`admin` profile, tenant authorization, session validity, CSRF and rate limits,
and use a **dedicated G5 review bearer token** (NOT reuse general shadow
evidence credentials). The backend separately requires explicit tenant
identity and role headers, a tenant-pinned private packet config, token of
at least 32 characters, disallows cookies and direct browser Origin, and
never accepts a caller-selected filesystem path, database, SQL or LLM prompt.
Untrusted users and other tenants receive **no source data**.

The handler contract (BFF translates GET query parameters to validated body
parameters; it does NOT allow raw GET bodies):

| Method/path | Behavior |
|---|---|
| GET `/v1/internal/g5-owner-review/status` | Counts only, G5/P3 fingerprints, revision; no source content |
| GET `/v1/internal/g5-owner-review/item` | One source record or P3 physical choices, only for authorized admin |
| POST `/v1/internal/g5-owner-review/decision` | Explicit classification/destinations or physical schema, column, rationale; never approves/activates |

Every read validates sealed G5/P3, 0600/0700 ownership and workbook provenance.
Every mutation uses an exclusive local lock (shared with the TTY), checks an
optimistic SHA-256 state revision, rejects unknown values/changed source,
writes a private **two-phase audit journal** (prepare / atomic session /
commit) and fsyncs before success. On interrupted audit, stale session or
torn update, it fails closed until an operator reconciles the private state.
Audit contains actor ID, kind/index, timestamp and state hashes, not source
content or token. All responses have no-store, nosniff and anti-framing
headers; errors intentionally contain no financial values.

**No approvals:** `accounting_approved=false`,
`context_activated=false`, `sql_executed=false` remain invariant.
The API never emits a financial signature, creates a canonical business
mapping or runs SQL. It only records choices to the existing private,
version-pinned review worksheet. The external independent HMAC approval
gate remains distinct and requires explicit action.

## Missing deployment/acceptance gates

1. Add a Product admin page and BFF route with existing auth/CSRF/tenant/
   audit policy. Do not fetch source content for unauthenticated or
   unauthorized viewers; never use public client-side credentials.
2. Implement an internal HTTP transport adapter for this pure handler with
   dedicated S2S auth and strict network origin, response size and request
   size limits, behind the existing private gateway. Do not mount it on
   the existing SQL/shadow token alone.
3. Confirm restricted private snapshot access, audit durability and recovery
   from half-committed event, then explicit operator authorization to
   enable the separate feature. There is no deployment authorization here.
4. The owner must still review financial meaning and table/column bindings
   against the **real source**. Product cannot approve by guess or auto-fill.
5. Only after signed financial context and second distinct real tenant,
   run novel questions and audited Shadow parity. Any financial SELECT-only
   execution requires a separate human authorization.

## Evidence so far

Nine synthetic tests exercise feature default-off, authorization, tenant
isolation, raw item visibility only to a tokenized admin, private physical
rationale, optimistic conflicts, durable audit, corruption fail-closed and
no SQL/activation. These tests are integrated into Offline validation; they
do **not** prove the Product BFF integration or actual deployed access.

OFFICIAL=n8n+Gemini; SHADOW=n8n+LangGraph+Gemini;
`LANGGRAPH_ALLOW_REAL_SQL_EXECUTION=false`.
