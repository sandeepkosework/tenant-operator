# Tenant Operator

Single entry point for onboarding tenants onto a hub-and-spoke Kubernetes
platform, entirely through GitOps. UI/API/automation talk only to this
FastAPI service; it is the only thing that writes to the GitOps repo, and it
never calls `kubectl apply`/`create`/`patch` against a **spoke** cluster
directly — Argo CD does the actual deploying, reacting to files this
operator commits. (The one deliberate write exception, and the one real,
non-echoed Kubernetes Job submission, are both called out explicitly below.)

```
POST /api/v1/tenant { tenantId, displayName, email, password, domain, services?, onlyListedServices?, haproxy?, godaddy? }
        │
        ▼
Validate → select spoke (sequential fill; capacity check/scale-out per env)
        │
Create Tenant CR on hub (intent record, echoed/logged -- see "Known limitations")
        │
Write per-tenant secrets to Vault (+ mirror to MongoDB) → render values.yaml → commit to Git
        │                                                            │
        ▼                                                            ▼
Poll Argo CD + Kubernetes for health                       ApplicationSet detects the file,
        │                                                   creates/syncs the Application
        ▼                                                   automatically
Seed databases first (does not depend on pod health): meta-builder Job (real MSSQL DB/login, when configured)
        │
        ▼
meta-builder Job succeeds → trigger bridge-meta-builder Job (real schema +
SQL inserts + full Mongo seed, ported from HBSS's legacy 02_sql_mongo.sh +
meta-builder/ Node.js scripts -- see "Bridge meta-builder Job" below)
```

Each spoke also gets a `SpokeCluster` CR on the hub, kept current with the
list of tenants placed there and counts against capacity — see
`GET /api/v1/cluster`.

## What this service actually does (and does not do)

- It is a **control-plane orchestrator**, not a workload. It never runs
  tenant application code itself.
- It writes exactly one artifact per tenant into a separate GitOps repo
  (`{GIT_REPO_URL}`, e.g. `k8s-infra-setup-testing`): a rendered
  `values.yaml` for the **qraie-bridge** Helm chart, under
  `{GIT_TENANTS_DIR}/{tenant.slug}.yaml` (default directory `tenants/`).
  An Argo CD `ApplicationSet` (applied once, by hand — see
  `templates/qraie-bridge-applicationset.example.yaml`) watches that
  directory and creates/syncs/prunes the per-tenant Argo CD `Application`
  automatically. This operator never talks to that `Application` object
  except to *read* its status back.
- Every tenant is provisioned onto **one chart**: qraie-bridge, a ~32-service
  conversion of a prototype docker-compose stack (redis, several API
  gateways/backends/UIs, IoT broker services, a scheduler, a calendar
  server, etc.). There is no second chart choice any more — see "The
  retired `workplace` chart" below.
- It owns its own small bookkeeping database (`tenants` table — see
  `app/models/tenant.py`), a Vault KV tree (`secret/k8s/<slug>/<service>`),
  and — optionally — a read-only-for-humans MongoDB mirror of that same
  Vault data, one database per tenant.

## Repo layout

```
tenant-operator/
├── app/                              the deployable FastAPI application
│   ├── main.py                       FastAPI app, CORS, mounts Socket.IO, creates DB tables on startup
│   ├── config.py                     all settings (pydantic-settings), env-var driven
│   ├── vault_bootstrap.py            loads this operator's OWN config from Vault, pre-Settings
│   ├── socketio_app.py               Socket.IO transport for tenant status push
│   ├── auth.py                       admin login token + X-API-Key check (guards every API route)
│   ├── static/ui.html                built-in web UI served at /ui (create tenant, service toggles, tenant table, step-by-step creation progress, delete)
│   ├── database.py                   SQLAlchemy engine/session (works against SQLite or Postgres)
│   ├── api/
│   │   ├── auth.py                   POST /api/v1/auth/login
│   │   ├── ui.py                     GET /ui
│   │   ├── tenant.py                 POST/GET/PUT/DELETE /api/v1/tenant + GET .../{id}/vault
│   │   ├── cluster.py                GET /api/v1/cluster[/{name}] -- SpokeCluster CR view
│   │   ├── meta.py                   GET /api/v1/meta/create-options -- service names, base domain, chart versions (feeds the UI form)
│   │   ├── vault.py                  PUT/GET /api/v1/vault/qraie-bridge-defaults -- shared per-service config
│   │   └── health.py                 GET /health (checks DB connectivity)
│   ├── models/
│   │   ├── tenant.py                 ORM model + TenantStatus enum + STATUS_PROGRESS map
│   │   └── schemas.py                Pydantic request/response models (TenantCreateRequest, etc.)
│   └── services/
│       ├── validation.py             request validation (400s) -- duplicate tenantId, environment sanity
│       ├── cluster_selector.py       sequential-fill spoke placement + capacity accounting
│       ├── spoke_scaler.py           capacity threshold -> new-spoke job (prod) / notify (stage)
│       ├── crossplane_service.py     prod-only: applies/watches a Crossplane OKE claim on the hub
│       ├── notifications.py          notification sink (log-only for now)
│       ├── status_bus.py             in-process pub/sub feeding the Socket.IO status push
│       ├── vault_service.py          qraie-bridge Vault schema: platform defaults + per-tenant secrets
│       ├── mongo_service.py          mirrors the same resolved env config into a per-tenant MongoDB database
│       ├── tenant_cr.py              builds/echoes the per-tenant Tenant CR on the hub (NOT applied for real)
│       ├── spoke_cr.py               builds/echoes the per-spoke SpokeCluster CR on the hub (NOT applied for real)
│       ├── meta_builder_job.py       submits the REAL MSSQL DB/login-seeding Job once a tenant is RUNNING
│       ├── bridge_meta_builder_job.py  submits the schema+inserts+Mongo-seed Job once meta_builder_job's Job succeeds
│       ├── helm_values.py            renders tenants/{slug}.yaml from the Jinja2 template + service allow/deny logic
│       ├── git_service.py            clone/commit/push to the GitOps repo (process-wide lock, single replica)
│       ├── argocd_service.py         read-only Argo CD status polling + failure classification
│       ├── kubernetes_service.py     read-only namespace/deployment/pod/pvc/ingress checks on spokes
│       └── provisioner.py            the async state machine tying all of the above together
├── templates/
│   ├── qraie_bridge_values.yaml.j2              per-tenant Helm values template (the ONLY tenant chart now)
│   └── qraie-bridge-applicationset.example.yaml one-time Argo CD ApplicationSet, applied by hand/CI
├── clusters.yaml                     default/example spoke registry, baked into the image -- see below
├── Dockerfile                        builds the operator image (app/, templates/, clusters.yaml, requirements.txt only)
├── requirements.txt
├── .env.example                      local-dev config template (not fully in sync with app/config.py -- see below)
├── .gitignore / .dockerignore
├── meta-builder/                     reference implementation the bridge-meta-builder Job's image is built from
│   ├── tenantBridgeMeta.js             the adapted Node.js script (ported from HBSS's legacy meta-builder/) -- see below
│   ├── bridge-schema-definition.js     Mongoose schemas for the Mongo-side seed (bridgeMetaInfo, sequence, etc.)
│   ├── actor.template.js               ControlOps default-actor template the Mongo seed inserts
│   ├── metaBridgeInfo_template.json    the tenant's bridgeMetaInfo doc template -- {{...}} placeholders, no real secrets
│   ├── QRaie-Table-Script.sql  the real CREATE TABLE schema, applied verbatim (bracket-substituted) per tenant
│   ├── QRaie-Database-Default-Inserts.sql  default SQL rows (admin MEMBER, TENANT, permissions, etc.) per tenant
│   ├── package.json / Dockerfile       node:20-slim image, deps baked in at build time -- see below
│   └── 02_sql_mongo.sh                 the ORIGINAL legacy bash script this was ported from, kept for reference only
├── deploy/                           raw Kubernetes manifests to run the operator itself (secondary path -- see below)
│   ├── deployment.yaml                Namespace/Deployment/Service/PVC
│   ├── spoke-readonly-rbac.yaml       baseline ServiceAccount/ClusterRole (every deployment)
│   ├── crossplane-rbac.yaml           Role/RoleBinding for the Crossplane claim CRD (prod only)
│   ├── clusters-configmap.stage.example.yaml  stage's real spoke registry
│   ├── clusters-configmap.prod.example.yaml   prod's real spoke registry (entirely separate spokes)
│   ├── configmap.example.yaml         non-secret config template
│   └── secret.example.yaml            secret config template (fill in, never commit)
└── helm-charts/                      THE deployment Helm chart actually used in production -- see helm-charts/README.md
```

`poc/` (a local no-cluster test harness) and the old generic `workplace`
tenant chart's own values template/ApplicationSet example
(`templates/values.yaml.j2`, `templates/applicationset.example.yaml`) have
been removed as part of this repo's dead-code cleanup — see "The retired
`workplace` chart" below.

## How it's written

- **FastAPI** (`app/main.py`) for the REST API, with **python-socketio**
  mounted alongside it at `/socket.io` (same host/port, no separate
  process) for push-based status updates — see "Live status" below.
- **SQLAlchemy 2.x**, engine URL fully driven by `DATABASE_URL` — always
  PostgreSQL (`postgresql+psycopg2://...`, the config default and what
  `requirements.txt`'s `psycopg2-binary` is there for). The Helm chart ships
  its own lightweight single-replica Postgres by default (`postgresql.enabled:
  true`, see `helm-charts/README.md`'s "Persistence" section) so no external
  database is required; point `DATABASE_URL` at a real external instance
  instead if you need one. SQLite is no longer supported in the chart.
  `Base.metadata.create_all()`
  runs on every startup (`app/main.py`'s `on_startup` hook) — fine for this
  scale of bookkeeping table; swap for real Alembic migrations if the schema
  starts changing under live data (`alembic` is already a pinned dependency,
  unused so far).
- **Pydantic v2 + pydantic-settings** (`app/config.py`) for typed,
  env-var-driven configuration — one `Settings` class, ~50 fields, every one
  overridable by a real environment variable, `.env` file, or (see below) a
  value pulled from Vault at process startup.
- **Jinja2** (`app/services/helm_values.py`) to render each tenant's
  `values.yaml` from `templates/qraie_bridge_values.yaml.j2` — a small
  template; qraie-bridge's own chart `values.yaml` already carries every
  service's image/env/volume defaults, so the per-tenant override only needs
  tenant identity, placement, and which services are disabled.
- **GitPython** (`app/services/git_service.py`) for all writes to the
  separate GitOps repo — clone-once, hard-reset-to-origin before every
  write (never a real merge, since this operator is the only writer),
  commit, push, all behind a process-wide `threading.Lock`.
- **The official `kubernetes` Python client**, used in three distinct,
  differently-scoped ways: read-only health checks against spoke clusters
  (`kubernetes_service.py`), a real `BatchV1Api.create_namespaced_job` call
  against the operator's own (hub) namespace (`meta_builder_job.py` and,
  once that Job succeeds, `bridge_meta_builder_job.py`), and a
  real `CustomObjectsApi` call against the hub for Crossplane OKE claims
  (`crossplane_service.py`, prod-only, opt-in).
- **httpx** for read-only Argo CD REST API polling (`argocd_service.py`).
- **hvac** for Vault KV v2 reads/writes (`vault_service.py`,
  `vault_bootstrap.py`) — both optional; the whole app runs with Vault fully
  disabled (the default) for local development.
- **pymongo** for the optional per-tenant env-config mirror
  (`mongo_service.py`) — also disabled by default.
- Non-root container: `Dockerfile` builds on `python:3.12-slim`, creates a
  `tenantop` user (uid 1000; not `operator`, which collides with a system
  group already baked into the base image), and only ever `COPY`s `app/`,
  `templates/`, `clusters.yaml`, and `requirements.txt` — `.dockerignore` is
  a second, redundant guardrail against `poc/`, `deploy/`, and this
  `README.md` ever leaking into the image even if the `Dockerfile` is later
  changed to `COPY . .`.

## Data model / state machine

One row per tenant in the operator's own database (`app/models/tenant.py`).
Key fields:

- `tenant_name` — the caller-supplied `tenantId`, human-chosen, **not**
  DB-unique (a `DELETED` tenant's name is reusable — soft delete via
  `deleted_at`, not a hard delete).
- `tenant_seq` — **legacy**: a sequential integer that older tenants were
  given, now `NULL` for every new tenant. `slug` (the `@property`) is the
  **one** identifier used for the Kubernetes namespace (`tenant-<slug>`), the
  Vault path prefix, the git filename, the Argo CD Application/Helm release
  name, the Tenant CR name, and the meta-builder Job name. For a new tenant it
  is just the bare `tenant_name` (`acme-corp`); an older tenant keeps its
  suffixed slug (`acme-corp-42`) so its existing namespace, secrets and git
  file stay valid. Creating a tenant whose name equals an existing tenant's
  slug (e.g. a new `acme-2` while `acme` with sequence 2 exists) is rejected
  with a 400. `slug` is never used for anything customer-facing.
- `tenant_number` — this tenant's number **across all spokes**: 1 for the first tenant ever placed, 2 for the
  next, whichever cluster it lands on (after 10 tenants on `spoke-1`, the first on `spoke-2` is 11). It is
  given when the cluster is chosen, counts deleted tenants too (a number is never reused), is **unique in the
  database** (a unique index, so two tenants placed at the same moment cannot share one: the one that loses
  simply takes the next number), and is shown as
  `tenantSeq` in the tenant-info file and as `tenantNumber` in the API. Unlike `tenant_seq` it is not part
  of the slug, so it changes no namespace or path. The column is added at startup (renamed from
  `cluster_seq`, the per-cluster first version), and tenants that already exist are numbered in creation
  order. The info file in git is rewritten the next time the tenant's status changes (archive, restore,
  update, delete).
- `helm_chart_version` — the **released chart version** this tenant is pinned to: a tag like
  `v0.1.0` of the chart repository. It is set from `HELM_CHART_VERSION` when the tenant is
  created, written into the tenant's values file as `chartVersion`, and read by the
  ApplicationSet as the chart's `targetRevision`, so the tenant keeps running exactly that
  chart. Merging to the chart's `main` changes nothing for it. It changes only when an update
  passes a new `chartVersion` (`PUT /tenant/{id}`), and then only for that tenant. Changing
  `HELM_CHART_VERSION` affects only tenants created afterwards. `NULL` means the tenant predates
  pinning: updates are refused (409) until it is pinned by sending `chartVersion` (the release it
  is running now), because re-rendering its file with no version would move it to a different
  chart. See the chart repository's `RELEASING.md` for how a release is cut.
- `app_type` — always `"qraie-bridge"` now (`server_default="qraie-bridge"`);
  kept as a real column only for API/DB back-compat, not settable per
  request any more. See "The retired `workplace` chart".
- `application` / `version` — vestigial NOT NULL columns seeded from
  `settings.default_application`/`default_version` at creation; not read
  anywhere in the qraie-bridge path (every service's image tag comes from
  that chart's own defaults).
- `disabled_services` — a JSON list of qraie-bridge service names this
  tenant does **not** get, computed from the request's `services`/
  `onlyListedServices` fields (see "Selecting which services a tenant
  gets" below) and rendered into the tenant's `values.yaml` as
  `disabledServices:`.
- `status` — a `TenantStatus` enum driving the whole workflow:

  ```
  PENDING -> VALIDATING -> GIT_COMMITTED -> (DB seeding) -> SYNCING -> RUNNING
  any step -> FAILED (error_message set)
  RUNNING -> DELETING -> DELETED
  RUNNING -> UPDATING -> SYNCING -> RUNNING
  RUNNING -> ARCHIVING -> ARCHIVED -> RESTORING -> SYNCING -> RUNNING
  ARCHIVED -> DELETING -> DELETED
  ```

  `ARCHIVED` is a stopped tenant that keeps everything (see "Archiving a tenant"); the
  `archived_at` column records when. A running tenant is archived before it is deleted.

  `STATUS_PROGRESS` maps each status to a rough 0–100 heuristic used by both
  the plain `GET` response's `progress` field and every status-push event
  (not meant to be precise — `SYNCING` alone can take anywhere from seconds
  to the full provisioning timeout).

## Authentication

Every API route and the Socket.IO endpoint require authentication. Only
`/health` (probes), `POST /api/v1/auth/login`, and the `/ui` page itself
(which holds no data) are open. Configure it in the `tenant-operator-secrets`
Secret (see `deploy/secret.example.yaml`):

| Setting | Purpose |
|---|---|
| `ADMIN_PASSWORD` | Password for the web UI / `POST /auth/login`. |
| `ADMIN_USERNAME` | Login username (default `admin`). |
| `API_KEY` | Optional static key for scripts/curl, sent as `X-API-Key`. Same access as the login token. |
| `ADMIN_TOKEN_SECRET` / `ADMIN_TOKEN_TTL_SECONDS` | Token signing secret (defaults to `ADMIN_PASSWORD`) and lifetime (default 28800 = 8h). |

### Getting and setting the credentials

Neither value is issued by the operator — you choose them and store them in
the `tenant-operator-secrets` Secret; the operator only compares what
callers send against what is configured.

1. **Generate the API key** (once):
   ```bash
   openssl rand -hex 32
   ```
2. **Store both values in the secret** (or put them in the manifest from
   `deploy/secret.example.yaml` and `kubectl apply` it):
   ```bash
   kubectl -n tenant-operator patch secret tenant-operator-secrets \
     -p '{"stringData":{"ADMIN_PASSWORD":"<password>","API_KEY":"<generated-key>"}}'
   kubectl -n tenant-operator rollout restart deploy/tenant-operator
   ```
   The restart is required — the operator reads them from its environment
   at startup. (They can alternatively be set in Vault at
   `secret/tenant-operator/config` as `admin_password` / `api_key`; real
   environment variables win over Vault.)
3. **Hand the API key only to the callers that need it** (scripts, CI, the
   portal) via *their* secret store. To read it back later:
   ```bash
   kubectl -n tenant-operator get secret tenant-operator-secrets \
     -o jsonpath='{.data.API_KEY}' | base64 -d
   ```

**Which to use:** `ADMIN_PASSWORD` is for humans (web UI, interactive
curl); `API_KEY` is for automation. Either alone is enough for its own use
case — a key-only setup works for curl/scripts but gives no `/ui` login.

**Rotation:** change the value in the secret, restart the operator, then
update the callers. The old value stops working at restart. Rotating
`ADMIN_PASSWORD` (or `ADMIN_TOKEN_SECRET`) also invalidates every
outstanding login token.

**Limitations:**
- There is **one shared API key**, not per-caller keys, so one caller can't
  be revoked without rotating it for all. Everyone with the key has full
  access, including delete.
- Login tokens are stateless and valid until they expire (8h default); there
  is no server-side logout/revocation.
- Credentials travel in headers — serve the operator over HTTPS (terminate
  TLS at the ingress), otherwise they are sent in clear text.
- `/docs` and `/openapi.json` are not protected (schema only, no data).
- No login rate-limiting or lockout.

**Fails closed:** if neither `ADMIN_PASSWORD` nor `API_KEY` is set, every
protected route returns `503`. Missing/invalid credentials return `401`.

Two ways to call the API:

```bash
# A) static API key (best for scripts)
curl -H "X-API-Key: $API_KEY" http://<operator-host>/api/v1/tenant

# B) login for a short-lived bearer token
TOKEN=$(curl -s -X POST http://<operator-host>/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"<ADMIN_PASSWORD>"}' | jq -r .token)
curl -H "Authorization: Bearer $TOKEN" http://<operator-host>/api/v1/tenant
```

### Web UI (`/ui`)

Open `http://<operator-host>/ui` and sign in with `ADMIN_USERNAME` /
`ADMIN_PASSWORD`. It refreshes itself every few seconds (paused while the tab
is hidden) and shows:

- **Summary tiles** — total, running, in progress and failed tenants; click one
  to filter. A search box matches name, domain and cluster; "Show deleted"
  includes deleted tenants.
- **New tenant** (header button) — a form for tenant ID, display name, admin
  email and password, domain (filled in as `<tenant id>.<BRIDGE_BASE_DOMAIN>`),
  chart version, plus a tick-box per service (all on by
  default; untick to leave one out). It sends `POST /api/v1/tenant`, then opens
  the new tenant's drawer to follow progress. The service list and chart
  versions come from `GET /api/v1/meta/create-options`.
- **Tenant table** — status badge, a progress bar with the **current step**
  (or "Failed at: <step>" with the bar stopped where it failed), cluster and
  namespace, and how long ago it was created.
- **Details drawer** (click a row) — the tenant's creation as a step-by-step
  timeline: *validate request, select cluster, check for existing resources,
  register tenant, write secrets to Vault, commit manifest to GitOps, create and
  seed databases, deploy and wait for pods, create default eRep, ready*. Each
  step shows its state (done / running / warning / skipped / failed), how long it
  took, and its latest message, such as the cluster it was placed on, the git
  commit, or the Argo CD health while waiting. A failed tenant shows the error
  and the step that failed. A **Services** section lists every service with a
  toggle; changes are applied with `PUT /api/v1/tenant/{id}` (the full
  service map), only while the tenant is running or failed and pinned to a chart
  version. Turning a service off removes its pods; turning one on needs its Vault
  secrets, which are written for every service when the tenant is created.
  Below are an activity log of every event and the
  tenant's details (ID, namespace, git commit, ...) with copy buttons.
- **Delete** — asks you to type the tenant name to confirm.

Older tenants created before step tracking have no history; the drawer says so
and the table falls back to the coarse status. The same data is available at
`GET /api/v1/tenant/{id}/progress` (ordered steps with state, timings, message,
an overall `percent`, and the raw `events`). Events are stored in the
`tenant_events` table, created automatically at startup, and are recorded
best-effort -- a failure to record one never affects provisioning.

### API docs (`/docs`)

Interactive API documentation is served at `/docs` (Swagger UI; `/doc`
redirects there) and `/redoc` (read-only), with the raw schema at
`/openapi.json`. It lists every endpoint with a summary, description,
request/response schemas and error codes, grouped by tag, plus the
authentication guide and status lifecycle. Click **Authorize** and either
paste a bearer token or enter the `X-API-Key` to use *Try it out*. The docs
pages themselves are open (schema only, no data); the endpoints they call
are not. Route `/docs`, `/redoc`, `/openapi.json` and `/doc` through your
ingress to reach them.

## Archiving a tenant

Archive stops a tenant without deleting anything, and restore brings it back as it was. A permanent
delete is a separate, later step, so a mistaken click on "Delete" no longer destroys a running tenant.

```
RUNNING --archive--> ARCHIVING --> ARCHIVED --restore--> RESTORING --> RUNNING
                                      \--delete--> DELETING --> DELETED
```

- **Archive** commits `archived: true` in the tenant's values file. The chart (from the release in
  `ARCHIVE_MIN_CHART_VERSION`) then renders every service at zero replicas and drops the ingress and
  autoscalers, and the operator waits until every Deployment the chart created for the tenant is at zero. Pods the chart does not own
  (the ereps erep-server started, labelled `app=erep`) are **left running** and are not waited for. Kept: the namespace, volumes, SQL and Mongo
  databases and logins, Vault secrets, registry and onboarding entries, git manifest. It still counts
  against its spoke's capacity, so a restore always fits.
- **Restore** commits the file without `archived` and waits for the pods like a normal rollout. Nothing
  is re-seeded: the databases were never touched.
- **Delete** is allowed from `ARCHIVED` or `FAILED`; a `RUNNING` tenant is refused with 409 unless
  `?force=true`. It removes the manifest and namespace; the databases and secrets stay unless you also pass `purge=true` (see "Purging a deleted tenant's data"), so the normal route is archive, then delete with purge.
- A tenant pinned to a chart release older than `ARCHIVE_MIN_CHART_VERSION` is refused (409): that chart
  would ignore `archived`, and the operator would report success with the pods still running. Update it
  to a newer `chartVersion` first.
- A failed archive leaves the tenant `FAILED` with the flag already committed; an update re-renders its
  file from the database and so starts it again.
- On upgrade the operator adds the `archived_at` column and the three new status values to an existing
  database itself at startup (`database.ensure_schema()`), so no manual migration is needed.

In the web UI a running tenant has **Archive**; an archived one has **Restore** and **Delete permanently**.
**Delete permanently** first runs the purge dry run and lists what exists in each data store (SQL, Mongo, Vault,
onboarding record). The "Also permanently delete its data" box is ticked when the operator would accept a purge
(`PURGE_ENABLED`, an allowed environment); otherwise it is greyed out with the reason and only the namespace and
manifest are removed. Nothing happens until you type the tenant name, and the button then sends
`DELETE ...?purge=true&confirm=<name>`.

## API

All routes below except `/health` require authentication (see above).

```
POST   /api/v1/auth/login        -> { token } (open; body { username, password })
POST   /api/v1/tenant            -> 202 Accepted, { tenantId, status: PENDING }
GET    /api/v1/tenant/{id}       -> current tenant record incl. status + progress
GET    /api/v1/tenant            -> list, filterable by ?environment=&status_filter=
PUT    /api/v1/tenant/{id}       -> update version/users/db size/services (only when RUNNING/FAILED)
POST   /api/v1/tenant/{id}/archive -> 202 Accepted, stops the tenant and keeps its data (RUNNING only)
POST   /api/v1/tenant/{id}/restore -> 202 Accepted, starts an ARCHIVED tenant again
DELETE /api/v1/tenant/{id}       -> 202 Accepted, tears down via git delete + Argo CD prune + namespace delete (a RUNNING tenant needs ?force=true; archive it first)
GET    /api/v1/tenant/{id}/vault -> this tenant's current Vault secrets (one path per qraie-bridge service)
GET    /api/v1/cluster           -> SpokeCluster CR content for every registered spoke
GET    /api/v1/cluster/{name}    -> SpokeCluster CR content for one spoke
GET    /api/v1/vault/qraie-bridge-defaults           -> current shared config for every qraie-bridge service
PUT    /api/v1/vault/qraie-bridge-defaults/{service} -> overwrite one qraie-bridge service's shared config
GET    /health                   -> liveness/readiness (checks DB connectivity via `SELECT 1`)
/socket.io                       -> Socket.IO status push (see "Live status" below)
```

There is **no** `GET /api/v1/tenant/{id}/events` SSE endpoint any more —
some in-repo comments are stale on this point (leftover from before the
Socket.IO migration); Socket.IO at `/socket.io` is the only push transport
today.

### Creating a tenant

```json
POST /api/v1/tenant   (needs `X-API-Key` or `Authorization: Bearer`, see "Authentication")
{
  "tenantId": "acme",
  "displayName": "Acme Corporation",
  "email": "admin@acme.com",
  "password": "StrongPassword123",
  "domain": "acme.example.com",
  "services": {"voxflow": false, "mcp-server": false},
  "onlyListedServices": false
}
```

Notes on the request shape (`app/models/schemas.py::TenantCreateRequest`):

- **No `appType`, `application`, or `version` fields exist any more.**
  Every tenant is provisioned onto qraie-bridge; there is nothing left to
  select. (See "The retired `workplace` chart".)
- **No `environment` field** — which environment (`prod`/`stage`) a tenant
  lands in is a deployment-time fact (`ENVIRONMENT` env var on *this*
  operator instance), not a per-request choice. One operator
  Deployment/release == one environment.
- `tenantId` becomes a Kubernetes namespace suffix — lowercase alphanumeric
  with optional hyphens (RFC-1123 label), max 50 chars (so
  `tenant-<tenantId>-<seq>` stays under Kubernetes' 63-char namespace cap).
  A name with a hyphen must be `<name>-bridgestg` (stage operator) or
  `<name>-bridge` (prod operator) — see **Tenant names** below.

**Tenant names (`app/services/tenant_ids.py`).** The Bridge frontend sends the
part of the host name before the first hyphen as the tenant ID on login, so for
`hbss-bridgestg` it sends `HBSS`. The meta-builder therefore stores that
first part wherever the login compares it, and the full name is used for
everything else:

| For `hbss-bridgestg` (stage) / `hbss-bridge` (prod) | |
|---|---|
| Login ID — SQL `MEMBER.username` / `MEMBER.tenant_id` / `TENANT.tenant_id`, Mongo `tenantObj.tenantId` | `hbss` / `HBSS` |
| Host, namespace, Vault path, SQL database | the full name |
| Mongo database (and the `MONGODB_URI` in Vault) | `<login ID>-bridge`, e.g. `hbss-bridge` (ControlOps builds this name from `TENANT_ID` itself) |

A tenant without a hyphen (`hbssf`) is unchanged: the whole name is the login
ID and its Mongo database is `<name>-bridge` (the same rule). Any other hyphenated name
(`acme-corp`, `my-co-bridgestg`) and the other environment's suffix are
refused with a 400, as is a name whose login ID an existing tenant already
has. The Job gets `TENANT_LOGIN_ID` and `MONGO_DB_NAME` for this; without them
(an older operator) the meta-builder behaves as before.

The services' `TENANT_ID` env (and `wfm-microservice`'s `TENANT_IDS`) is the login
ID too: the operator writes `tenant.loginId` into the tenant's values file and the
chart uses it in place of `tenant.name`. That needs chart release `LOGIN_ID_MIN_CHART_VERSION`
or later (default `v0.1.12` — set it to the release that carries the chart change); creating or updating a `<name>-bridgestg` tenant on an older
chart is refused with a 400. Older tenants get no `loginId` line and are unchanged.
- `services` (`dict[str, bool]`) + `onlyListedServices` (`bool`) control
  which of qraie-bridge's ~32 services this tenant gets — see next section.
- `password` is used only in-memory, to pass an admin credential through to
  the meta-builder DB-seeding Job trigger later in the flow. **It is never
  persisted** to the tenant row.

### Selecting which services a tenant gets

Two modes, both validated against the fixed set of ~32 known service names
(`helm_values.QRAIE_BRIDGE_SERVICE_NAMES` — an unknown name in `services`
is a 400, not a silent no-op):

- **Opt-out (default, `onlyListedServices=false`)** — `services` is sparse;
  only entries set to `false` do anything. `{"voxflow": false}` disables
  just voxflow; everything else stays enabled.
- **Opt-in / allowlist (`onlyListedServices=true`)** — every service **not**
  explicitly set to `true` is disabled. `{"services": {"bridge": true,
  "qraie-redis-shared": true}, "onlyListedServices": true}` runs only those
  two, without spelling out the other ~30 as `false`. Setting
  `onlyListedServices=true` with no service set to `true` is rejected (it
  would disable every service).

`helm_values.compute_disabled_services()` turns this into the flat list
rendered as the chart's `disabledServices:` key — **never** as a `services:`
override, because Helm replaces an entire list wholesale rather than
merging it; a per-tenant `services:` override would have to repeat the
chart's whole ~32-entry array just to skip a couple.

### Polling and live status

Poll `GET /api/v1/tenant/{id}` for status transitions — every response
includes a `progress` field (0–100) even without using the push transport.
For a live loading bar without polling, use Socket.IO
(`app/socketio_app.py`, mounted at `/socket.io`):

```js
import { io } from "socket.io-client";

const socket = io("http://localhost:8000", { auth: { token } }); // or { apiKey }
socket.emit("subscribe", { tenantId: id });
socket.on("status", ({ status, progress, errorMessage }) => {
  updateLoadingBar(progress);
  if (status === "RUNNING" || status === "FAILED") socket.disconnect();
});
socket.on("error", ({ message }) => console.error(message));
```

It emits the current status immediately after `subscribe`, then one event
per subsequent transition, and stops once a terminal status
(`RUNNING`/`FAILED`/`DELETED`) is reached — the server-side subscription
(`status_bus.py`'s in-process pub/sub) is cleaned up at that point, or on
client disconnect, whichever comes first. This is **single-replica, in-memory
only** — see "Known limitations".

## The provisioning workflow (`app/services/provisioner.py`)

Runs as a plain FastAPI `BackgroundTask` today (swap-in point for a real
task queue is called out below). For a fresh `POST /api/v1/tenant`:

1. **VALIDATING** — `validation.py` rejects a duplicate active `tenantId`
   and confirms this deployment's own `ENVIRONMENT` is in
   `allowed_environments`.
2. **Cluster selection** — `cluster_selector.select_cluster()` picks a
   spoke via **sequential fill**: clusters are tried in the order they
   appear in `clusters.yaml`/`clustersConfig`, and a tenant lands on the
   first one not yet at capacity for its environment — spoke-1 fills
   completely before spoke-2 ever gets a tenant. Live counts come from this
   operator's own database (`ACTIVE_STATUSES` — everything except
   `DELETED`/`FAILED`), not from Kubernetes.
3. **Capacity check** (`spoke_scaler.maybe_trigger_spoke_scale`) — fires a
   parallel, non-blocking new-spoke job in prod once a spoke crosses its
   scale-out threshold, or a notification in stage (no autoscaling there).
4. **SpokeCluster CR upsert** (`spoke_cr.py`) — echoed/logged, not applied
   for real (see "Known limitations").
5. **Tenant CR creation** (`tenant_cr.py`) — echoed/logged, not applied for
   real either; returns a synthetic `(name, uid)` pair the way a real API
   server would.
6. **Vault secrets written** (`vault_service.write_initial_qraie_bridge_tenant_secrets`)
   — deliberately **before** the GitOps handoff, not after `RUNNING`: the
   tenant workload's own Vault Agent/VSO sidecar blocks its pod from
   starting until these paths exist, so writing them late would be a
   chicken-and-egg deadlock. The same resolved data is mirrored into
   MongoDB right after (`mongo_service.write_tenant_env_config`).
7. **Render + commit `values.yaml`** (`helm_values.py` + `git_service.py`)
   → **GIT_COMMITTED**.
8. **Meta-builder Jobs** — right after the GitOps commit and **before** the
   pod-health wait: submits the real MSSQL DB/login-seeding Job (see
   below), then **blocks** on it via `meta_builder_job.wait_for_job()`
   before triggering the second, bridge-meta-builder Job (schema +
   inserts + Mongo seed — see "Bridge meta-builder Job" below). The second
   Job connects to MSSQL *as* the tenant's own freshly-created login, which
   only exists once the first Job has actually finished — hence the block.
   This runs before the wait because both Jobs need only the Vault secrets
   and the SQL/Mongo servers, while services that connect to SQL Server
   cannot become Ready until the login exists: seeding after `RUNNING`
   deadlocks such a tenant. A seeding failure is logged and skips the
   dependent Job; it does not fail the tenant by itself.
9. **SYNCING** — poll Argo CD + Kubernetes until healthy or timeout (see
   "Argo CD failure monitoring" below) → **RUNNING** or **FAILED**. A tenant
   that ends `FAILED` still has its databases (the preflight check refuses
   a reused name until they are dropped).

`PUT /api/v1/tenant/{id}` (only accepted from `RUNNING`/`FAILED`) re-renders
and re-commits `values.yaml` with the updated version/users/db size/service
selection, then re-runs the same Argo CD/Kubernetes wait loop.
`DELETE /api/v1/tenant/{id}` removes the tenant's manifest from git, deletes
its namespace directly (the one deliberate write exception — see below),
and polls until the namespace is gone. The tenant's data stores are **kept**
unless a purge is requested — see "Purging a deleted tenant's data" below.

## Argo CD failure monitoring

Scoped entirely to **a tenant's own rollout**
(`provisioner._wait_for_argocd_and_k8s`, runs for both onboarding and
`PUT` updates) — tenants are **not** monitored after reaching `RUNNING`.
Built on `argocd_service.classify()`, which fails fast instead of silently
retrying for the full `PROVISIONING_TIMEOUT_SECONDS` (default 900s):

- Argo CD reports a **definitive failure** (the last sync operation itself
  `Failed`/`Error`) → straight to `FAILED` with Argo's own message, on the
  very next poll. Note: **Degraded health alone is *not* treated as
  definitive** — Argo CD commonly reports a resource as transiently
  Degraded while an already-succeeded sync is still settling (e.g. an
  `ExternalSecret` not yet caught up); only a failed/errored *operation*
  short-circuits the wait.
- Argo CD itself is **unreachable** (network error, 5xx, timeout) for
  `ARGOCD_UNREACHABLE_FAIL_AFTER` (default 5) consecutive polls → `FAILED`,
  with a notification firing on the *first* unreachable poll so an operator
  finds out immediately rather than only once the tenant gives up.
- Anything else (Progressing, Suspended, a transient blip, or Argo reporting
  Healthy+Synced while this operator's own `kubernetes_service.is_fully_ready`
  check still disagrees — e.g. an ingress LB not provisioned yet) → keeps
  polling.

## qraie-bridge Vault integration

`app/services/vault_service.py` writes one Vault KV v2 path per chart
service: `secret/k8s/<tenant-slug>/<service>` (plus one extra
tenant-wide `secret/k8s/<tenant-slug>/service-common` path for shared
Redis/gateway config), consumed by the qraie-bridge chart's three-layer
`envFrom` (org-wide `secret/k8s/tenant-common` — maintained by hand, never
written by this operator — then `service-common`, then the service's own
path; a later layer wins on a shared key). The prefix is `VAULT_TENANT_SECRET_PREFIX`
(default `k8s`); it has to match the chart's `secret/k8s/<tenant.id>/...` paths. Tenants
created before this layout live under the old `secret/tenants/<slug>/...`
(shared path named `common`) and must be copied across with
`scripts/migrate-vault-tenant-secrets.sh` before the chart is switched. `QRAIE_BRIDGE_SERVICE_KEYS` (in code, not just ad-hoc `vault kv
put` commands) lists, per service, exactly which env keys its Vault path
holds — currently ~32 services' worth, each expanded and cross-checked
against the original docker-compose stack this chart was converted from.
**Read that dict directly for the authoritative, current key list per
service** — it's too large and too likely to drift to usefully duplicate
here; below is the mechanism, not the full schema.

**Empty keys are not written to Vault.** A pod's environment is built from three
secrets -- `secret/k8s/tenant-common`, then `<tenant>/service-common`, then the
service's own `<tenant>/<service>` -- and a later one wins on a key it defines,
*even with an empty string*. The operator used to write every key of every
service (empty where no platform default was configured), so an empty
`GLOBALAPIBASEURL` in the service's own secret silently overrode the real value
set once in `tenant-common`. It now writes only keys that have a value, so a
shared value in `tenant-common` (or `service-common`) reaches the pods. A key with
no value anywhere is simply absent from the pod's environment instead of empty.
Tenants created before this change keep their empty keys until removed. Either
use the API (no Vault CLI needed; the operator's own Vault token does the work):

```bash
curl -s -X POST -H "X-API-Key: $API_KEY" "$OP/api/v1/tenant/$ID/vault/prune-empty" | jq            # dry run
curl -s -X POST -H "X-API-Key: $API_KEY" "$OP/api/v1/tenant/$ID/vault/prune-empty?apply=true" | jq # rewrite
```

(`POST /api/v1/tenant/{id}/vault/prune-empty`: per service path it reports `ok`,
`would_prune`/`pruned` with the removed keys, `skipped` when every key is empty, or
`missing`; it needs the operator's Vault policy to allow writing the tenant's
paths, which it already does at tenant creation) or the script
`scripts/prune-empty-vault-keys.sh <tenant-slug> [--apply]` (needs the `vault`
CLI and `jq`). Secrets are read at pod start and refreshed from Vault
hourly: after changing Vault, restart the pods.

**`FABREQ_COMMAND_ENDPOINT_MAP` and `MCP_SERVER_URL` are derived per tenant and live only
in `service-common`.** They are the in-cluster addresses of two services -- the chart's
per-tenant Kubernetes Services, not the Docker container names the old compose file
used (`http://wfm-microservice:9001`, `http://mcp-server:10011/mcp`, which don't resolve
on Kubernetes):

| Key | Value for tenant `hbss-013` |
|---|---|
| `FABREQ_COMMAND_ENDPOINT_MAP` | `http://hbss-013-wfm-microservice:9001` |
| `MCP_SERVER_URL` | `http://hbss-013-mcp-server:10011/mcp` |

(A tenant id starting with a digit gets the chart's `t-` prefix:
`http://t-00042-acme-mcp-server:10011/mcp`.) The operator writes them into
`secret/k8s/<tenant>/service-common` -- the layer every service of the tenant shares --
and into **no other** path, because a service's own secret sits above `service-common`
in the pod's environment and would override it. Platform defaults for these keys are
ignored. The ports are `WFM_MICROSERVICE_PORT` and `MCP_SERVER_PORT` in
`vault_service.py`; keep them in step with the chart.

**Every service therefore receives `MCP_SERVER_URL` -- including `tranops-backend`,
which used to have its own, different value** (the old compose used
`https://mcp-slm-client.qryde.net/get_conversations` for it). If `tranops-backend`
needs its own address it can no longer get it from Vault by this key.

Tenants created before this: `POST /api/v1/tenant/{id}/vault/sync-shared-keys` sets both
keys in `service-common` and **removes them from every other path of the tenant,
whatever their value** (the report lists what each path had). Dry run by default; add
`?apply=true` to write. Then let the chart re-sync and restart the tenant's pods.

**`TENANT_ID`, `VIRTUAL_HOST`, `REDIS_HOST`, `REDIS_PORT` and `REDIS_URL` are set by the chart, not Vault.**
helm-chart-bridge puts them in every service's env (`commonEnv` for `TENANT_ID` =
`tenant.name` and `VIRTUAL_HOST` = `tenant.domain`; `serviceRefEnv` for the Redis host
and port, and enrollment-api's `REDIS_URL`), and chart-set env wins over the Vault secrets. The operator therefore no longer
writes these keys to Vault (`CHART_PROVIDED_KEYS` in `vault_service.py`); the
per-service mapping it returns, mirrored to Mongo, still has them. `REDIS_PASSWORD` stays
in Vault (the same value for every service). The bridge meta-builder Job derives
`REDIS_HOST` with `vault_service.tenant_redis_host()` instead of reading it back. The
two Redis-only services keep `TENANT_ID` so their Vault path is not empty. Tenants created
before this keep the old keys in Vault; they are harmless, since the chart's value wins.
`POST /api/v1/tenant/{id}/vault/prune-chart-provided-keys` removes them (dry run by default,
`?apply=true` to write; `REDIS_PASSWORD` is kept, and a path that would be left empty is
skipped). Check `differs` in the report first: an older tenant's `TENANT_ID` may still be the
slug, and the pods then move to the bare tenant name. Deploy the chart change first.

**`TENANT_ID` is the bare tenant name, not the slug.** Every service's Vault
secret gets `TENANT_ID=<tenant_name>` (e.g. `hbss-010`), matching what the seed
Job uses for the Mongo database (`tenant_ids.mongo_db_name`) and `tenantObj.tenantId`
(the login ID — which differs from `TENANT_ID` for a `<name>-bridgestg` tenant),
and what infra-runner used. (It was the slug, `hbss-010-45`, which made the apps
use a second, unseeded database, `hbss-010-45-bridge`.) `TENANT_IDS`,
which only `wfm-microservice` carries, is still the slug. `TENANT_KEY` is no longer
derived: it comes from the base secret or the platform defaults. Only
newly created tenants are affected; an existing tenant's Vault secrets keep the
slug until changed by hand.

**`PerplexityToken` comes from `secret/k8s/tenant-common`.** Put
`PerplexityToken` (the key name is the pod env var name, so keep it exact) in
that hand-maintained path: the tenant pods receive it from there, and the
bridge meta-builder Job copies the same value into the tenant's
`bridgeMetaInfo.workplace.PerplexityToken` in Mongo (passed as the
`PERPLEXITY_TOKEN` env var; no image rebuild needed). The operator's Vault
policy therefore needs **read** on `secret/data/k8s/tenant-common`. If the path,
the key, or read access is missing, tenant creation still succeeds with an
empty token and an `ERROR` is logged naming the exact path/key, e.g.
`[vault] key 'PerplexityToken' is missing in secret/k8s/tenant-common`
(with `VAULT_ENABLED=false` it is only a warning). The Mongo copy is a
snapshot taken at creation; rotating the token later updates the pods (within
the 1h refresh) but not existing tenants' Mongo documents.

Every key falls into exactly one of three buckets when a new tenant's
secrets are written (`write_initial_qraie_bridge_tenant_secrets`):

1. **`QRAIE_BRIDGE_TENANT_DERIVED_KEYS`** (`TENANT_ID`,
   `TENANT_IDS`, `DB_USER`, `DB_NAME`, `DB_SCHEMA`) — set to the tenant's
   own `slug`. Must be unique per tenant: a shared value here would mean
   every tenant's seeding Job operates on the *same* database/login,
   silently colliding.
2. **`QRAIE_BRIDGE_GENERATED_KEYS`** (`REDIS_PASSWORD`, `DB_PASSWORD`,
   `RADICALE_AGENT_PASS`, `JWT_SECRET`,
   `G_JWT_SECRETKEY`, `G_RT_SECRETKEY`) — a fresh, random,
   complexity-guaranteed value generated per tenant
   (`_generate_secret()` guarantees at least one upper/lower/digit/symbol
   character, since a uniform draw can otherwise land on a password MSSQL's
   default complexity policy rejects). *`WORKPLACE_DM_*` here is an env key
   name inherited from the `bridge-cp-conductor` service's own third-party
   integration naming — it has nothing to do with the retired
   `appType="workplace"` tenant chart discussed below; it just happens to
   share the word.*

   **`WORKPLACE_DM_PASSWORD` is not in that list on purpose.** It is the password
   `bridge-cp-conductor` uses to log in as the built-in `QraieBot` user when it sends
   a direct message, so it must be QraieBot's real credential, which the seed
   creates. The operator therefore generates that credential once
   (`vault_service.generate_qraie_bot_credential()`: a password and its bcrypt hash),
   writes it to `secret/k8s/<slug>/qraie-bot`, puts the **hash** in
   `WORKPLACE_DM_PASSWORD` (what the old compose files carried), and passes the same
   pair to the seed Job as `QRAIE_BOT_PASSWORD` / `QRAIE_BOT_PASSWORD_HASH`. The seed
   stores that pair (SQL `system_api_accesstokens`, Mongo `workplace.authTokenPassword`,
   the actor templates) instead of inventing its own, so Vault and the databases hold one
   credential. `WORKPLACE_DM_PASSWORD_AS=plain` puts the plain password in Vault instead,
   if a server version needs that form. A tenant created before this keeps its old
   values until its Vault value is set to its `workplace.authTokenPassword` and the
   conductor is restarted.
3. **Two keys with their own dedicated derivation, not a platform default**:
   - `VIRTUAL_HOST` → the tenant's own `domain` from the request, verbatim.
     Safe to derive automatically (unlike every other self-referencing URL
     key) because it never has a service-specific path suffix.
   - `MONGODB_URI` → built from `mongo_env_config_uri` (the same shared
     Mongo instance credentials `mongo_service.py` already uses) with the
     tenant's own `slug` inserted as the database-name path segment
     (`vault_service._tenant_mongodb_uri()`). This gives every service that
     needs Mongo (`controlops-server`, `erep-server`, `tranops-backend`,
     `iot-broker-config`, `iot-broker-data`) that tenant's own isolated
     database rather than a value from platform defaults — the source
     reference data this schema was built from showed some services
     sharing one fixed database name across every tenant, which defeats
     tenant isolation, so this was deliberately changed to derive per
     tenant instead.
4. **Everything else** — copied from that service's current
   `secret/qraie-bridge/platform-defaults/<service>` entry (or `""` if
   never configured). This is genuinely shared business/integration config
   (external API URLs/credentials, hosts, flags) — the same for every
   tenant in *this* environment, set once via:

   ```
   PUT /api/v1/vault/qraie-bridge-defaults/tranops-backend
   {"SLM_API_URL": "...", "SLM_PASSWORD": "..."}
   ```

   This only affects tenants provisioned **after** the call — an existing
   tenant's `secret/k8s/<slug>/<service>` was written once at its own
   creation and is not kept in sync with later platform-default changes.

Inspect what's currently stored for one tenant via
`GET /api/v1/tenant/{id}/vault`. With `VAULT_ENABLED=false` (the default),
every write above still runs, just logged/echoed instead of actually
reaching a Vault server — this lets the whole onboarding flow be exercised
locally with zero Vault setup.

**Local/dev Vault**: Vault's own `--dev` mode (in-memory, auto-unsealed,
fixed root token `"root"`) is enough to test this against a real Vault
server — point `VAULT_ADDR` at it and `VAULT_TOKEN=root`. Not for anything
resembling production (no persistence, no real auth).

## MongoDB env-config mirror (`app/services/mongo_service.py`)

A **read-only-for-humans mirror**, not a source of truth for anything — the
qraie-bridge chart's own `envFrom` (reading Vault) is what pods actually
consume at runtime. Disabled by default (`mongo_env_config_enabled=false`);
when enabled, `write_tenant_env_config()` mirrors the *exact same* resolved
env data `vault_service.write_initial_qraie_bridge_tenant_secrets()` just
wrote (passed straight through, never re-derived or re-classified) into:

- **One MongoDB database per tenant, named after the tenant's `slug`**
  (e.g. `hbss-14`) — shared by every service belonging to that tenant, not
  one database per service.
- **One collection per "service group"** within that database
  (`QRAIE_BRIDGE_SERVICE_GROUPS` — mirrors the chart's own ingress-path
  prefixes where a service has one, e.g. `controlops`, `galaxy`,
  `workplace` — this `workplace` is a service-group label for the
  `qraie-api-gateway`/`qraie-ui`/`admin-panel`/`microservice-qraie` family,
  also unrelated to the retired tenant chart of the same name — or grouped
  by service-name family for internal services with no ingress path of
  their own).
- **One document per service**, `_id` = service name, `replace_one(...,
  upsert=True)` so a later tenant update replaces rather than duplicates
  that service's document.

**Optional: one shared database instead of one per tenant.** Set
`MONGO_ENV_CONFIG_SHARED_DB` (e.g. `tenant-env-config`) and every tenant's
documents go into a single collection, `tenant_env_config`, of that one
database -- `_id` is `<slug>/<service>`, with `tenant`, `service` and `group`
fields (indexed on `tenant`) -- instead of a database per tenant named after
its slug. Unset (the default) keeps today's layout. Only the *mirror* is
affected: each tenant's application data stays in its own `<tenant>-bridge`
database (the seed assumes one database per tenant: global `UR`/`E`/`PC`
counters, fixed actor/device IDs, paycodes with no tenant field). Switching an
existing deployment doesn't move old per-tenant mirror databases.

## Default eRep setup (`app/services/erep_setup.py`)

The equivalent of infra-runner's step 07: once a tenant is `RUNNING`, the
operator POSTs a default eRep ("Noah", payload in
`templates/erep_default_payload.json`, with a per-tenant email
`erep-noah-<tenant_name>@example.com`) to the tenant's erep-server API. **On by
default** -- set `EREP_SETUP_ENABLED=false` to skip it.

- **URL:** `EREP_SETUP_URL_TEMPLATE`, default
  `https://{domain}/galaxy/erepapi/api/ereps` (`{domain}` = the tenant's ingress
  host; `{tenant}` and `{slug}` also available). Success is HTTP 200/201.
- **Reachability:** it calls the tenant's *public* URL, so wherever the operator
  runs it needs DNS, a trusted TLS cert (or `EREP_SETUP_VERIFY_TLS=false`) and
  egress to that host. The operator never writes to a spoke cluster's API and the
  spokes aren't reachable by in-cluster DNS from the hub, so there is no
  in-cluster shortcut -- point the template at any address that works instead.
- **Retries:** `EREP_SETUP_ATTEMPTS` (12) x `EREP_SETUP_RETRY_DELAY_SECONDS` (10)
  -- pods can be Ready before the ingress path is live.
- **If the URL isn't reachable** (e.g. local dev, no DNS/TLS), every tenant
  spends the full retry window (12 x 10s = 2 minutes) before the failure is
  logged -- set `EREP_SETUP_ENABLED=false` there, or lower `EREP_SETUP_ATTEMPTS`.
- **Failure policy:** by default a failure is logged and the tenant stays
  `RUNNING`; set `EREP_SETUP_REQUIRED=true` to mark it `FAILED` instead
  (infra-runner failed the whole run).
- **Not idempotent**, like infra-runner's: it runs once at the end of creation,
  is not retried after a success, and is not called on update. Re-running it by
  hand would create a second eRep.
- **Auth:** infra-runner sent no credentials and neither does this. If the
  erep-server API requires auth, this step needs a header added.

## Edge HAProxy routes (`app/services/edge_service.py`, `app/api/edge.py`)

Gives every tenant `https://<tenant domain>` through the edge HAProxy (a container on the
edge host, `stg-k8-db01`). HAProxy's shared frontend sends a request to the backend named
`host_<Host header>`, so a tenant is reachable as soon as **one backend file** exists in the
edge host's `conf.d/`. The operator makes and removes that file. **Off by default**
(`EDGE_ENABLED=false`).

```
tenant RUNNING -> [edge step] ssh edge@205 "add hbssf.qraie.ai 192.168.85.207:443"
                  edge-apply: validate -> render template -> haproxy -c on a copy -> install -> graceful reload
user -> *.qraie.ai -> HAProxy (TLS) -> backend host_hbssf.qraie.ai -> spoke ingress VIP -> tenant pods
```

- **Per tenant, off by default:** the create request takes `haproxy` and `godaddy`, **both false when
  omitted**. `haproxy: true` publishes that tenant on the edge HAProxy; `godaddy: true` also creates its own
  GoDaddy A record. The two are independent (a record with no route points at the edge host, which answers
  `no such tenant` for it). Asking for one the operator is not set up for (`EDGE_ENABLED`, or
  `EDGE_DNS_ENABLED`) returns **409** before anything is created. The choice is stored on the tenant
  (`haproxy` / `godaddy` in `GET /tenant/{id}`), so restore, delete and `POST /edge/sync` honour it: sync never
  adds what a tenant declined. A tenant created before this existed has `null` and follows the operator-wide
  switches, so the routes it already has are kept. `GET /meta/create-options` reports which switches are
  available (`edge`), and the web form shows two unticked checkboxes only for those. The operator-wide
  settings below are the master switches; the request flags choose per tenant.
- **When:** after the tenant is `RUNNING`, before the default eRep (which calls the public URL). Also
  re-asserted on restore. On delete (`DELETED`) the file is removed; **archive keeps it** (the ingress is
  gone while archived, so users get the ingress's 404 until restore).
- **What the operator sends:** only `add <domain> <upstream>`, `remove <domain>` or `list`, validated
  on both ends. It never sends HAProxy config: the file is rendered by a **template on the edge host**
  (`/opt/edge/templates/tenant.cfg.tpl`), so a bug or a stolen key cannot put arbitrary config in front
  of every tenant, and changing a timeout is one edit on the edge host, not an operator release.
- **The upstream is per spoke:** `edge_upstream` in the cluster registry (`clusters.yaml`), the spoke's
  ingress-nginx LoadBalancer (MetalLB) address, e.g. `192.168.85.207:443` -- never a node IP. A second
  spoke gets its own address; its tenants' files point there, and nothing else changes. Add each spoke's
  address to `/opt/edge/allowed-upstreams` before its first tenant. `EDGE_DEFAULT_UPSTREAM` covers a
  spoke with no `edge_upstream`; with neither, the step reports an error rather than guess an address.
- **SSH:** `paramiko`, with a key (`EDGE_SSH_KEY_PATH`) or, for now, a password (`EDGE_SSH_PASSWORD`),
  and the edge host's key **pinned** (`EDGE_SSH_HOST_KEY`; an unknown or changed key is refused).
  The password is a credential: it goes in the Secret (chart `secret:` / `existingSecretName`), never the
  ConfigMap or Git, and is never logged. What the login may do is decided on the edge host:
  - **Dedicated `edge` user (recommended, even with a password):** sshd `ForceCommand
    /opt/edge/bin/edge-apply` for that user, so the login can run nothing else. Leave `EDGE_SSH_COMMAND`
    empty.
  - **An existing account (stop-gap):** set `EDGE_SSH_USER` to it and `EDGE_SSH_COMMAND` to
    `sudo -n /opt/edge/bin/edge-apply --run`; the command is then sent as one quoted argument. That
    account has a shell, so its password is as powerful as the account -- replace it with the dedicated
    user later (only these settings change).

  Connection failures are retried (`EDGE_ATTEMPTS` x `EDGE_RETRY_DELAY_SECONDS`); a refusal is not.
- **Failure policy:** a failed route is logged and shown as a warning on the `edge` step and the tenant
  stays `RUNNING`; `EDGE_REQUIRED=true` marks it `FAILED` instead. A failed removal never fails a delete.
- **Idempotent:** adding an existing route says `unchanged`, removing a missing one says `absent`.
- **Repair:** `GET /api/v1/edge/routes` compares the edge host with the tenants (`missing` = URL does not
  work, `orphans` = file with no live tenant). `POST /api/v1/edge/sync` adds the missing routes (for
  tenants created before this was switched on, or after rebuilding the edge host); `?prune=true` also
  removes orphans, `?rewrite=true` re-sends every route (after changing a spoke's `edge_upstream`).
- **DNS record per tenant (`EDGE_DNS_ENABLED`, and `godaddy: true` on the request):** after the route, a `dns` step creates the
  tenant's own GoDaddy A record, `<tenant>.<domain>  A  <edge address>`, by running `edge-apply dns-add
  <domain>` on the edge host. The **GoDaddy key stays on the edge host** (`/opt/edge/.env`, root only; the same
  one certificate renewal uses) and is never given to the operator. The edge host only ever writes records that
  point at the address in its `dns.conf`, only removes a record that points there, and refuses reserved names
  (`www`, `mail`, `ns1`, ...), so a stolen operator login cannot rewrite the rest of the zone. Same failure
  policy as the route (`EDGE_REQUIRED`); removed on delete, kept on archive. Needs a GoDaddy account allowed to
  use the DNS API (GoDaddy gates it by account: a `403 ACCESS_DENIED` means it is not). `GET /edge/routes` adds
  a `dns` section (`missing`, `orphans`, `error`); `POST /edge/sync` creates missing records and
  `?pruneDns=true` deletes orphan ones -- its own flag, because a record pointing at the edge host is not
  necessarily a tenant's.
- **Setup:** the edge host side (`bin/edge-apply`, the template, `allowed-upstreams`, the `edge` user,
  `authorized_keys`, `sudoers`) is in the edge folder's README; the operator side is the `EDGE_*` settings
  below, an SSH key Secret (chart value `edge.sshKey.existingSecretName`, mounted at `/secrets/edge`) and
  `edge_upstream` per spoke.

## Shared tenant registry (database `qraieai`)

Like infra-runner, which wrote one record per tenant into a shared `qraieai`
database, the operator can keep one small record per tenant in a database
shared by **all** tenants. **On by default** (set `QRAIEAI_REGISTRY_ENABLED=false`
to disable); uses the same server and credentials as the mirror
(`MONGO_ENV_CONFIG_URI`), and does nothing -- with a single warning -- until that
is set.

- **Where:** database `QRAIEAI_DB_NAME` (default `qraieai`), collection
  `QRAIEAI_REGISTRY_COLLECTION` (default `tenants`), one document per
  tenant with `_id` = the tenant slug.
- **Not** infra-runner's `bridge_port_allocations`: that collection holds VM
  port ranges (`startPort`/`endPort`) a legacy allocator may read, and
  Kubernetes tenants have no ports. Writing into it would risk corrupting that
  allocation, so tenant-operator uses its own collection.
- **Fields:** `tenantId`, `tenantName`, `slug`, `displayName`, `domain`,
  `environment`, `cluster`, `namespace`, `status`, `errorMessage`, `deletedAt`,
  `source` (`tenant-operator`), `createdAt`, `updatedAt`.
- **Kept current:** written from `provisioner._set_status`, so the record
  follows the tenant (`PENDING` ... `RUNNING`/`FAILED` ... `DELETED`) and is
  *marked* `DELETED` with `deletedAt` on delete, never removed.
- **Best-effort:** a Mongo failure is logged as a warning and never fails or
  delays the tenant (after one failed attempt it skips further tries for 60s).

## Bridge meta-builder Job (`app/services/bridge_meta_builder_job.py`)

Separate from `meta_builder_job.py` above, which only creates the empty
database + login. This Job does everything after that: applies the real SQL
schema (`QRaie-Table-Script.sql`), runs the SQL default-data inserts
(`QRaie-Database-Default-Inserts.sql`), and fully seeds this tenant's own
MongoDB (a `bridgeMetaInfo` aggregate document, an admin user + auth/RBAC
record, default WFM lookup data, default ControlOps actors, default IoT
lookups/devices). Ported from HBSS's legacy bare-metal `02_sql_mongo.sh` +
its sibling Node.js `meta-builder/` scripts — the reference implementation
this was adapted from lives verbatim in this repo's own `meta-builder/`
directory, alongside the adapted copy that ships inside the operator's own image
(`/opt/meta-builder`, see the Dockerfile) and that the Job runs.

Same gating and trigger point as `meta_builder_job.py`: only fires once a
tenant reaches `RUNNING`, and only if the tenant has a `controlops-server`
Vault secret with a `DB_NAME` — skipped and logged otherwise, not treated as
a failure. Unlike the legacy script, this Job never talks to Vault itself
(no `vault` binary/token baked into its image) — tenant-operator hands over
everything it needs as plain env vars, sourced from the same Vault reads
`meta_builder_job.py` already does.

**Two tenant identifiers, used for two different purposes — do not conflate
them.** This was the single biggest source of bugs porting the legacy
script, and matters if this Job is ever touched again:

- **The bare `tenant.tenant_name`** (e.g. `hbss`, not the sequence-suffixed
  `slug`) is used for Mongo database naming (`<tenant_name>-bridge`) and
  domain construction (`<tenant_name>-bridge<stg-suffix>.<domain>`) —
  confirmed against a real legacy hostname
  (`hbss-bridgestg.qraie.ai` only decomposes correctly as
  `tenant_name="hbss"` + `"-bridge"` + `"stg"` + `".qraie.ai"`, never the
  slug). This matches the legacy script's own `TENANT_ID` CLI arg exactly.
- **`DB_NAME`** (the tenant's `slug`, e.g. `hbss-15` — the same value
  `meta_builder_job.py` already used to create the real database/login) is
  the value that must be used for every *SQL-side* identifier: the
  connection's `database:` field, `USE [...]`/`INSERT INTO [...].dbo.X`
  identifiers in both SQL files, and `IDENT_CURRENT(...)` calls. Using the
  bare tenant name here connects to a database that doesn't exist — which
  SQL Server reports as a login failure, not "database not found", which is
  what made this bug hard to spot live.
- The inserts file (but not the schema file) also uses the *bare* tenant
  name as ordinary **row data** (`MEMBER.username`, `TENANT.tenant_id`,
  etc.) — matching Mongo's own `bridgeMetaInfo.tenantObj.tenantId`
  convention, not the SQL identifier convention. `runTenantDefaultInserts()`
  takes both values separately (`tenantId` for data, `dbName` for
  identifiers) specifically so these two never get conflated again. `tenantId`
  for data is the login ID (`TENANT_LOGIN_ID`), the part of a
  `<name>-bridgestg` name before the first hyphen.

**SQL identifiers built from `DB_NAME` must stay bracketed.** A tenant
slug always contains a hyphen (the sequence suffix), and SQL Server parses
an *unbracketed* identifier containing a hyphen as a subtraction expression
(`CREATE TABLE hbss-15.dbo.X` → `hbss - 15 . dbo . X`), surfacing as
`Incorrect syntax near '-'.` — a latent bug in the legacy bash script too
(never triggered there since legacy tenant IDs were bare names without
hyphens). Every identifier substitution in `tenantBridgeMeta.js` brackets
the value; if you add a new substitution, bracket it too.

**`GO` is stripped and the script is executed as multiple batches.** `GO`
is a `sqlcmd`/SSMS client-side batch separator, not valid T-SQL — the
`mssql` npm package's `.batch()` sends whatever it's given to the server
verbatim, so a literal `GO` in the schema script (after `USE [tenantId]`)
gets rejected as `Incorrect syntax near 'GO'.` `executeSqlScript()` splits
on standalone `GO` lines and runs each resulting batch in order on the same
connection, matching what `sqlcmd -i` does natively.

**Two settings are `Optional[str] = None` by default but functionally
required.** `BRIDGE_DLM_SECRET_KEY` and `BRIDGE_SLM_KB_AUTH_PASSWORD` feed
the Mongo seed's shared `dlmObj` block (an LLM/RAG integration config, the
same for every tenant) — `tenantBridgeMeta.js` calls `requireEnv()` on both,
which throws if the resolved value is empty. If these are left unset on the
live deployment, this Job will fail for *every* tenant, not just be skipped
(unlike the `MSSQL_ADMIN_*` gating above, which fails soft) — set them
before relying on this Job in any real deployment.

**Failure handling and re-runs.** Both seeding Jobs run right after the GitOps
commit (before the pod-health wait) and are waited on, not fire-and-forget: if
the DB-creation Job or this Job fails (retries exhausted), can't be
submitted, or times out, the tenant is marked `FAILED` immediately, with
`errorMessage` naming the Job and the `kubectl logs` command -- instead of
waiting out the pod timeout, or reaching `RUNNING` with an empty database
(the schema/data Job isn't something the pods' health depends on). A
deliberate *skip* -- no `MSSQL_ADMIN_*`/`MONGO_ENV_CONFIG_URI`, or no
`controlops-server` secret -- is still just logged, not a failure. Job
failure is judged from the Job's terminal `Failed` condition, not
`status.failed` (which is already >0 after the first failed pod while
`backoffLimit` is still retrying).

`tenantBridgeMeta.js` is safe to re-run, so Job retries (`backoffLimit: 2`) and
manual re-runs don't collide:

- It first checks the tenant's SQL database: **already seeded** (all schema
  tables + a `TENANT` row) → exits 0 without touching anything; **partial**
  (some but not all tables, e.g. from a manual run) → fails with a clear
  message rather than guessing.
- All Mongo seeding runs **before** the SQL write and is idempotent (upserts;
  the admin user, default employees and paycodes are reused/skipped if they
  already exist; no extra `UR`/`E`/`PC` sequence numbers are burned).
- The schema + default inserts are then applied in **one SQL transaction**
  (SQL Server DDL is transactional), so a failure leaves the database
  unchanged and a retry starts clean. The bot/web credentials are regenerated
  on each attempt and overwrite the previous attempt's in Mongo, so Mongo and
  SQL always agree once an attempt succeeds.

**Runs inside the operator.** The meta-builder is baked into the operator image
(`/opt/meta-builder`, with Node) and the operator runs it as a child `node` process, with no
Kubernetes Job and no image pull. The operator and the seed are always the same version: rebuild
and redeploy the operator image after changing anything in `meta-builder/`. The script gets its
secrets as environment variables of that process only (not the operator's own env, and never in a
Job spec); its output is logged live as `[bridge-meta] tenant=... | <line>`. A failed run is retried
twice (10s apart), a run past 300s is killed, and when every attempt fails the tenant is marked
FAILED with the last lines of the output. At most `BRIDGE_META_BUILDER_MAX_CONCURRENT` (default 2)
seeds run at once. The operator pod must reach the SQL Server and MongoDB (it ran in the same
namespace as the old Job, so the same network path), and needs memory for a few hundred MB per
running seed.

**Verification status**: the schema/inserts/Mongo-seed logic above was
fully verified against a real MSSQL server and a real MongoDB by manually
constructing and applying both Jobs' `batch/v1` YAML by hand (bypassing
tenant-operator's own trigger code entirely, since OCIR image-pull-secret
gaps meant no test tenant's own pods could reach `RUNNING` at the time).
The trigger code path itself (`provisioner.py` → `meta_builder_job` →
`bridge_meta_builder_job`, gated on real `RUNNING`) has **not** yet been
exercised end-to-end through a live `POST /api/v1/tenant` call — treat that
integration as unverified until it has been.

## The retired `workplace` chart

Earlier, tenants could be provisioned onto **either** qraie-bridge, or a
second, generic single-image "workplace" chart (`poc/chart-workplace`),
selected via an `appType` request field, with `application`/`version`
request fields mapping to that chart's `image.repository`/`image.tag`, and
its own generic `redis`/`database`/`mongo`/`jwt` Vault shape
(`PUT`/`GET /api/v1/vault/common`). That chart was only ever a demo/POC —
never used for a real tenant — and has been fully retired as of this
repo's dead-code cleanup:

- `appType`, `application`, and `version` no longer exist as
  `TenantCreateRequest` fields — every tenant is qraie-bridge, full stop.
- `poc/` (the entire local no-cluster test harness, including
  `poc/chart-workplace/`) has been deleted from the working tree.
- `templates/values.yaml.j2` (the generic chart's values template) and
  `templates/applicationset.example.yaml` (its ApplicationSet) have been
  deleted — only `templates/qraie_bridge_values.yaml.j2` and
  `templates/qraie-bridge-applicationset.example.yaml` remain.
- `Tenant.app_type`/`.application`/`.version` remain as real, `NOT NULL`
  DB columns (dropping them would need a migration this codebase doesn't
  have yet) — always `"qraie-bridge"`/`settings.default_application`/
  `settings.default_version` now, and still surfaced on `TenantResponse`
  for API back-compat.
- A stale reference survives in
  `templates/qraie-bridge-applicationset.example.yaml`'s own comments
  (mentions "the two appTypes'" and a counterpart
  `templates/applicationset.example.yaml` that no longer exists) — cosmetic
  only, doesn't affect behavior, but worth cleaning up next time that file
  is touched.
- `helm-charts/templates/NOTES.txt`'s example `curl` still includes
  `"appType": "qraie-bridge"` in its sample request body — also stale;
  `TenantCreateRequest` will simply ignore that unknown field today (Pydantic
  models here don't reject extra fields by default), but it should be
  removed from the example.

## Configuration reference

Full source of truth: `app/config.py`'s `Settings` class (~50 fields,
grouped and commented by subsystem). `.env.example` is a **local-dev
template and is not fully in sync with it** — e.g. it references
`META_BUILDER_JOB_IMAGE`, which is not a real `Settings` field any more
(the seeding Job's image is now hardcoded to
`mcr.microsoft.com/mssql/server:2022-latest` in `meta_builder_job.py`, not
configurable), and it doesn't mention `MSSQL_ADMIN_HOST`/`MSSQL_ADMIN_PORT`/
`MSSQL_ADMIN_USER`/`MSSQL_ADMIN_PASSWORD` or the `MONGO_ENV_CONFIG_*` keys
at all. Treat `app/config.py` as authoritative; `.env.example` as a rough
starting point.

Selected settings worth knowing about explicitly:

| Setting | Default | Notes |
|---|---|---|
| `ADMIN_PASSWORD` / `API_KEY` | unset | Auth — see "Authentication". At least one must be set or every API route returns 503. |
| `PURGE_ENABLED` | `false` | Allows `purge=true` / `POST /tenant/{id}/purge`. Off means purge requests are refused (a dry run still works). |
| `PURGE_ALLOWED_ENVIRONMENTS` | `["stage"]` | Environments whose tenants may be purged. |
| `PURGE_SQL_TIMEOUT_SECONDS` | `180` | How long the SQL purge Job may run. |
| `WORKPLACE_DM_PASSWORD_AS` | `hash` | Form of the QraieBot password given to `bridge-cp-conductor` as `WORKPLACE_DM_PASSWORD`: `hash` (bcrypt, as in the old compose files) or `plain`. The seed stores the same credential either way. |
| `ENVIRONMENT` | `stage` | Which environment *this* deployment serves — drives spoke capacity thresholds. One deployment = one environment. |
| `DATABASE_URL` | `postgresql+psycopg2://...` | Points at the Helm chart's own lightweight in-chart Postgres by default (auto-assembled, see `helm-charts/README.md`'s "Persistence" section); set it yourself to use a real external Postgres instead. SQLite is no longer supported in the chart. |
| `VAULT_ENABLED` | `false` | Gates every real Vault write in `vault_service.py`; `false` means log/echo only. |
| `MONGO_ENV_CONFIG_ENABLED` | `false` | Gates the read-only MongoDB mirror in `mongo_service.py`. |
| `MONGO_ENV_CONFIG_URI` | unset | Full Mongo connection string, also the base for each tenant's derived `MONGODB_URI` (see above). |
| `MONGO_ENV_CONFIG_SHARED_DB` | unset | Collapse the mirror into one shared database (collection `tenant_env_config`) instead of one database per tenant. |
| `QRAIEAI_REGISTRY_ENABLED` | `true` | Keep one record per tenant in the shared registry database — see "Shared tenant registry". |
| `EREP_SETUP_ENABLED` / `_REQUIRED` | `true` / `false` | Create the default eRep after a tenant is RUNNING; `_REQUIRED` fails the tenant if it can't — see "Default eRep setup". |
| `EREP_SETUP_URL_TEMPLATE` | `https://{domain}/galaxy/erepapi/api/ereps` | Where the eRep is POSTed; also `_VERIFY_TLS`, `_ATTEMPTS`, `_RETRY_DELAY_SECONDS`, `_TIMEOUT_SECONDS`. |
| `EDGE_ENABLED` / `EDGE_REQUIRED` | `false` / `false` | Publish each tenant on the edge HAProxy over SSH; `_REQUIRED` fails the tenant if the route can't be made — see "Edge HAProxy routes". |
| `EDGE_DNS_ENABLED` | `false` | Also create each tenant's GoDaddy A record through `edge-apply` (needs `EDGE_ENABLED`; the GoDaddy key stays on the edge host) — see "Edge HAProxy routes". |
| `EDGE_SSH_HOST` / `_PORT` / `_USER` | unset / `22` / `edge` | The edge host and the login whose key is locked to `edge-apply`. |
| `EDGE_SSH_KEY_PATH` / `EDGE_SSH_PASSWORD` | unset | How to log in: a private key file, or a password (**Secret only**). One of them is required. |
| `EDGE_SSH_HOST_KEY` | unset | The edge host's public key to pin (required). |
| `EDGE_SSH_COMMAND` | empty | For a normal account not locked to `edge-apply`: `sudo -n /opt/edge/bin/edge-apply --run`. Empty when the login's forced command is `edge-apply`. |
| `EDGE_DEFAULT_UPSTREAM` | unset | `ip:443` of the spoke ingress, for a spoke with no `edge_upstream` in `clusters.yaml`. Also `EDGE_ATTEMPTS` (3), `_RETRY_DELAY_SECONDS` (3), `_TIMEOUT_SECONDS` (20). |
| `QRAIEAI_DB_NAME` / `QRAIEAI_REGISTRY_COLLECTION` | `qraieai` / `tenants` | Where the registry records go. |
| `GIT_REPO_URL` / `GIT_BRANCH` / `GIT_TENANTS_DIR` | — | The GitOps repo and directory tenant manifests are committed into. |
| `GIT_BRIDGE_TENANTS_DIR` | `bridge-tenants` | **Currently unused by any live code path** — `_tenants_dir_for()` in `provisioner.py` always returns `GIT_TENANTS_DIR` now that there's only one chart/one tenant flow. Kept because `git_service.py`'s functions already accept a `tenants_dir` override and nothing currently calls them with it; harmless to leave set. |
| `MSSQL_ADMIN_HOST` / `..._PORT` / `..._USER` / `..._PASSWORD` | unset | Admin login the meta-builder Job uses to create each tenant's real MSSQL database + login. Both host and password must be set for the Job to actually run — otherwise it's skipped (logged, not failed). |
| `BRIDGE_META_BUILDER_JOB_NAMESPACE` | `tenant-operator` | Namespace the bridge-meta-builder Job is submitted into — same namespace as the meta-builder Job, no cross-namespace RBAC needed. |
| `META_BUILDER_DIR` / `NODE_BINARY` | `/opt/meta-builder` / `node` | Where the meta-builder script lives in the operator image and the Node binary that runs it (see "Bridge meta-builder Job"). |
| `BRIDGE_META_BUILDER_MAX_CONCURRENT` | `2` | How many tenants' schema/data seeds may run at once inside the operator. |
| `HELM_CHART_VERSION` | `v0.1.0` | The released chart version (a tag, `vMAJOR.MINOR.PATCH`) **new** tenants are created on. Existing tenants keep the version they are pinned to; see `helm_chart_version` above. An invalid value stops the operator from starting. |
| `ARCHIVE_MIN_CHART_VERSION` | `v0.1.3` | The first chart release that understands `archived: true`. A tenant pinned to an older release cannot be archived. An invalid value stops the operator from starting. |
| `LOGIN_ID_MIN_CHART_VERSION` | `v0.1.12` | The first chart release that reads `tenant.loginId`. A `<name>-bridgestg` / `<name>-bridge` tenant cannot be created or moved onto an older one. An invalid value stops the operator from starting. |
| `BRIDGE_BASE_DOMAIN` | `qraie.ai` | The public domain every tenant's hostname is built under, matching the legacy convention (`<tenant_name>-bridge<stg-suffix>.<this>`). |
| `BRIDGE_DLM_SECRET_KEY` / `BRIDGE_SLM_KB_AUTH_PASSWORD` | unset | Shared (not per-tenant) secrets for the Mongo seed's `dlmObj` block — **functionally required, not optional**: the Job's `requireEnv()` throws if either is empty, failing the Job for every tenant, not skipping it. Set both before relying on this Job in any real deployment. |
| `ARGOCD_UNREACHABLE_FAIL_AFTER` | `5` | Consecutive unreachable polls before a rollout fails fast — see "Argo CD failure monitoring". |
| `CROSSPLANE_ENABLED` | `false` | Prod-only; gates whether `spoke_scaler.py` applies a real Crossplane claim vs. a log-only simulation. |
| `KUBECONFIG_PATH` | unset (in-cluster) | kubeconfig with one context per spoke, used **read-only** against every spoke. |
| `HUB_KUBECONFIG_PATH` / `HUB_KUBE_CONTEXT` | unset (in-cluster) | Only for local/dev access to the hub from outside it — the real hub deployment leaves these unset since the operator already runs *on* the hub. |

No `ARGOCD_APPSET_NAME` setting exists — it was found to be fully unused
dead code and removed from `Settings` as part of this cleanup; if you see
it referenced anywhere else, that reference is stale.

## Local development

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # fill in real values (see caveats above)
uvicorn app.main:app --reload
```

With `VAULT_ENABLED=false`, `MONGO_ENV_CONFIG_ENABLED=false`,
`CROSSPLANE_ENABLED=false` (all defaults) and `DATABASE_URL` pointed at any
reachable Postgres (a local `docker run -e POSTGRES_PASSWORD=... -p
5432:5432 postgres:16-alpine` is the quickest option), the entire onboarding
flow runs end-to-end with nothing external except a reachable git remote and
(if you want the Argo CD wait loop to resolve) a reachable Argo CD/Kubernetes
spoke. Every optional integration echoes/logs what it would have done
instead of failing outright when disabled.

`Base.metadata.create_all()` runs on startup for convenience. For anything
beyond local dev, switch to Alembic migrations (already a pinned
dependency, not yet wired up):

```bash
pip install alembic
alembic init migrations
# point migrations/env.py at app.database.Base.metadata and DATABASE_URL,
# then: alembic revision --autogenerate -m "init" && alembic upgrade head
```

## Deploying the operator itself

Two paths exist in this repo; **the Helm chart under `helm-charts/` is the
primary, currently-used one** — it's what's actually deployed as the Argo CD
`Application` named `tenant-operator` on the hub cluster. Full instructions,
image versioning, and the live-deployment operational notes (including a
real gotcha around `existingSecretName` and Secret patches) are in
**`helm-charts/README.md`** — read that for the real deployment story.

`deploy/*.yaml` is a secondary, plain-manifest path — the same
Namespace/Deployment/Service/PVC/RBAC objects the Helm chart also renders,
written out by hand instead of templated. It's kept as a manual/reference
alternative for anyone who'd rather not use Helm, but it is **not** what's
currently running, and it has drifted slightly from the current code —
e.g. `deploy/configmap.example.yaml`'s `META_BUILDER_JOB_IMAGE` key isn't
consumed by any current `Settings` field (see "Configuration reference"
above). If you use `deploy/` for a real deployment, double-check its
ConfigMap/Secret keys against `app/config.py` first.

```bash
docker build -t your-registry/tenant-operator:latest .
docker push your-registry/tenant-operator:latest

cp deploy/configmap.example.yaml deploy/tenant-operator-config.yaml   # fill in, don't commit
cp deploy/secret.example.yaml deploy/tenant-operator-secrets.secret.yaml
cp deploy/clusters-configmap.stage.example.yaml deploy/tenant-operator-clusters.yaml   # or the prod one

kubectl apply -f deploy/tenant-operator-config.yaml
kubectl apply -f deploy/tenant-operator-secrets.secret.yaml
kubectl apply -f deploy/tenant-operator-clusters.yaml
kubectl apply -f deploy/spoke-readonly-rbac.yaml
kubectl apply -f deploy/crossplane-rbac.yaml   # prod only
kubectl apply -f deploy/deployment.yaml
```

You'll also need to separately create `tenant-operator-git-ssh-key` and
`tenant-operator-kubeconfig` Secrets — not templated here since their
contents are environment-specific credentials.

## One-time platform setup (before the operator's first request)

1. **Git repo**: a separate GitOps repo (e.g. `k8s-infra-setup-testing`)
   with a `tenants/` (or your configured `GIT_TENANTS_DIR`) directory and a
   copy of the qraie-bridge chart under `charts/qraie-bridge`.
2. **ApplicationSet**: apply
   `templates/qraie-bridge-applicationset.example.yaml` to Argo CD once, by
   hand or via platform CI — its git-directory generator creates/removes
   the per-tenant Argo CD `Application` automatically whenever this
   operator commits or deletes a file.
3. **Register spoke clusters with Argo CD** (`argocd cluster add <context>`)
   and list them in the environment's clusters registry (name/context/
   region/environments/max_tenants — see `clusters.yaml` and
   `deploy/clusters-configmap.*.example.yaml`). **Stage and prod must never
   share a spoke.**
4. **Argo CD API token** — read-only access to Application status is
   sufficient.
5. **Kubeconfig** with a context per spoke, scoped to **read-only** RBAC
   (Deployments/Pods/PVCs/Ingresses/Namespaces) — the operator never writes
   to a spoke directly.
6. **Git deploy key** (SSH) or PAT (HTTPS) with write access to the GitOps
   repo.
7. **Database**: Postgres only. The Helm chart provisions a lightweight
   single-replica instance itself by default (`postgresql.enabled: true`) —
   nothing to set up by hand unless you point `DATABASE_URL` at a real
   external Postgres instead.
8. **MSSQL admin login** (optional but needed for real DB seeding): set
   `MSSQL_ADMIN_HOST`/`..._PORT`/`..._USER`/`..._PASSWORD` and make sure the
   operator's ServiceAccount can create `batch/v1` Jobs in its own
   namespace (`meta_builder_job_namespace`). If you also want the bridge
   meta-builder Job's schema/inserts/Mongo seed to actually succeed (not
   just the DB/login creation), also set `BRIDGE_DLM_SECRET_KEY` and
   `BRIDGE_SLM_KB_AUTH_PASSWORD` — see "Bridge meta-builder Job".
9. **Crossplane** (prod only, optional): install Crossplane + an OKE
   provider/Composition on the hub, matching the shape
   `crossplane_service.build_oke_claim()` sends, then set
   `CROSSPLANE_ENABLED=true`.
10. **Vault** (optional): a token (or Agent-injected token file) with write
    access under `VAULT_KV_MOUNT`/`VAULT_TENANT_SECRET_PREFIX`, then
    `VAULT_ENABLED=true`. Set the shared qraie-bridge platform defaults via
    `PUT /api/v1/vault/qraie-bridge-defaults/{service}` before onboarding
    tenants that need real values there.

## Known limitations (read this before relying on anything below in prod)

- **Single replica by design.** `git_service.py`'s write lock and
  `status_bus.py`/Socket.IO's pub/sub are both plain in-process state —
  correct for exactly one pod. `BackgroundTasks` also only runs in the
  process that received the HTTP request, so there's no crash recovery: if
  the pod restarts mid-provision, that tenant is stuck in whatever status
  it was last in. `provisioner.py`'s functions are already plain functions,
  so wrapping them as Celery tasks (with the git lock moved to a Postgres
  advisory lock, and the status bus to Redis pub/sub) is the natural next
  step, not a rewrite.
- **Tenant CR and SpokeCluster CR are intent records, not real CRDs —
  still true.** `tenant_cr.py` and `spoke_cr.py` build the objects and
  `logger.info`/`print()` the equivalent `kubectl apply` rather than
  calling the Kubernetes API. No CRDs are installed anywhere for this.
- **The meta-builder Job is REAL now — this is a correction to older
  documentation.** `meta_builder_job.py` submits an actual
  `BatchV1Api.create_namespaced_job` call (in-cluster config, since the
  operator runs on the hub where the Job also runs) once a tenant reaches
  `RUNNING`, *if* `MSSQL_ADMIN_HOST`/`MSSQL_ADMIN_PASSWORD` are configured
  and the tenant has a `controlops-server` Vault secret with a `DB_NAME`
  (the one qraie-bridge service whose schema models a real DB connection).
  It reuses the platform's own `mcr.microsoft.com/mssql/server` image
  purely for its bundled `sqlcmd` — no separate image is built. If either
  precondition is missing, it's skipped and logged, not treated as a
  failure (a missing DB integration shouldn't fail an otherwise-successful
  onboarding).
- **Bridge meta-builder Job: logic verified manually, trigger path not yet
  verified live.** `bridge_meta_builder_job.py` (schema + inserts + Mongo
  seed, see its own section above) has had its actual SQL/Mongo logic
  proven correct against real servers, but only via hand-constructed Jobs —
  the real `RUNNING`-gated trigger from `provisioner.py` has not yet been
  exercised end-to-end. Also note `BRIDGE_DLM_SECRET_KEY`/
  `BRIDGE_SLM_KB_AUTH_PASSWORD` are unset by default and functionally
  required (see "Configuration reference") — confirm both are set before
  trusting this Job in a real deployment.
- **Vault write is secrets-only for most services; MSSQL is the one
  exception with real account provisioning.** `vault_service.py` generates
  and writes credentials for every qraie-bridge service, but for most of
  them (Redis passwords, JWT secrets, etc.) nothing in this codebase
  creates the underlying account those credentials describe — the target
  infra must already accept whatever lands in Vault, or you provision those
  accounts separately. MSSQL is the exception: the meta-builder Job above
  does create the real database + login matching `DB_NAME`/`DB_USER`/
  `DB_PASSWORD`, closing that gap for the one service it's wired up for.
- **New-spoke provisioning: Crossplane for prod, notify-only for stage** —
  and even the Crossplane path stops at "cluster exists and is Ready";
  registering it with Argo CD and adding it to the clusters registry are
  still separate, deliberate steps, logged clearly when the claim goes
  Ready.
- **Placement is sequential-fill, not load-balanced** — spoke-1 always
  fills before spoke-2 receives a tenant. This is what makes a scale-out
  threshold a meaningful, single-spoke event.
- **RBAC**: the kubeconfig used against each *spoke* should be read-only —
  writes there only ever happen via Argo CD reading git. The *hub* is the
  exception, with two narrowly-scoped real write paths: `batch/v1` Jobs in
  the operator's own namespace (meta-builder), and one Crossplane claim CRD
  in one namespace (prod only). The one write against a *spoke* directly is
  namespace `delete` — Argo CD's `CreateNamespace=true` creates a tenant's
  namespace but never tracks/prunes it, so `delete_tenant()` deletes it
  directly or it would stay `Active` forever.
- **Namespace-per-tenant assumes single-tenant-per-namespace charts**
  labelled `app.kubernetes.io/instance=<tenant.slug>` — adjust the label
  selector in `kubernetes_service.py` if a chart labels differently.

## Pre-provisioning checks (`services/preflight.py`)

A tenant's SQL Server database/login is named after the bare tenant name
(`DB_NAME`/`DB_USER` = the `tenantId`, no sequence number) and its MongoDB
database is `tenant_ids.mongo_db_name(tenantId)` (`<login ID>-bridge`, lower case). Tenant deletion removes the namespace but
never drops those databases, so a reused `tenantId` would collide with the
earlier tenant's data -- or, worse, overwrite a live tenant's namespace,
secrets and git file.

**`POST /api/v1/tenant` therefore checks, synchronously and before creating
anything** (not even the tenant's row in the operator's own database), whether
any trace of that `tenantId` exists:

- SQL Server: a database or login named `<tenantId>`
- MongoDB: the tenant's database (see above) already has collections
- Argo CD: an Application named `<tenantId>` (what runs the tenant's services)
- every spoke of this operator's environment: a namespace `tenant-<tenantId>`
  (or an older `tenant-<tenantId>-<n>`) with its PVCs, or a PersistentVolume
  still claimed from one

Results:

- **409 Conflict** -- something exists. Example `detail`: `tenant id 'hbss' already
  exists: SQL database 'hbss' already exists on 192.168.85.205; namespace
  'tenant-hbss' already exists on cluster 'stg-spoke'. Nothing was created.`
- **503** -- a check could not be completed (a spoke, Argo CD, SQL Server or
  Mongo is unreachable), so the name can't be proven unused; nothing is created.
  Note that one unreachable spoke blocks creation of any tenant until it is
  reachable again or removed from `clusters.yaml`.
- **202** -- clear; provisioning starts.

The provisioner repeats the check against the cluster the tenant is placed on
right before it writes anything, in case something appeared in between; a
failure there marks the tenant `FAILED` ("preflight failed, nothing was
created"). The SQL check runs as a short read-only Job on the hub and reads its
answer from the container termination message, so it needs only the existing
Job create/get/list and Pod get/list permissions -- which makes `POST /tenant`
take a few seconds (up to `PREFLIGHT_SQL_TIMEOUT_SECONDS`) longer than before.

Set `PREFLIGHT_ENABLED=false` to bypass it (for example when deliberately
re-provisioning onto an existing database). To reuse a `tenantId` otherwise,
purge the deleted tenant (next section) or drop its SQL database + login and
its Mongo database by hand.

## Purging a deleted tenant's data (`services/purge_service.py`)

A plain delete leaves the tenant's data behind. A **purge** removes it, and only
ever runs when explicitly requested:

| Removed | How |
| --- | --- |
| Onboarding-server record | the tenant's document (upper-case login ID, with a `connectionString`) in the `tenants` collection of the global database; the server has no delete route |
| Mongo `<tenant name>-bridge` | `drop_database` |
| Mongo env-config mirror | the database named after the slug, or, with `MONGO_ENV_CONFIG_SHARED_DB`, only this tenant's documents there |
| SQL database and login | a Job on the hub (same pattern as the preflight check): single-user, `DROP DATABASE`, `DROP LOGIN` |
| Vault secrets | every version and the metadata under `secret/<VAULT_TENANT_SECRET_PREFIX>/<slug>/` |

**Kept on purpose** (the audit trail): the Postgres row (soft-deleted), the registry
record (marked `DELETED`) and the tenant-info file in git. The hub `Tenant` CR is not
a step: `create_tenant_cr()` only echoes it, so nothing exists to delete.

```
DELETE /api/v1/tenant/{id}?purge=true&confirm=<tenant name>   # delete, then purge
POST   /api/v1/tenant/{id}/purge?confirm=<tenant name>        # purge an already DELETED tenant (202, background)
POST   /api/v1/tenant/{id}/purge?dry_run=true                 # report what exists and would go; removes nothing. Works for an ARCHIVED, FAILED or DELETED tenant, and says whether a real purge would be accepted (purgeAllowed)
```

**Safeguards**
- Off by default: `PURGE_ENABLED=false`. Even when on, the tenant's environment must be
  in `PURGE_ALLOWED_ENVIRONMENTS` (default `["stage"]`), so a prod operator refuses.
- `confirm` must equal the tenant name (not needed for `dry_run`).
- The tenant must be `DELETED`, and no other, live tenant may have the same name:
  a newer tenant that reused the name owns the same databases, so the purge is refused.
- Names are validated before they reach Mongo, T-SQL or a Vault path. `admin`, `local`,
  `config`, `test`, `qraieai` and the shared env-config database are never dropped, and a
  mirror database holding collections the operator does not create is left alone.
- Each step is independent: one that fails (SQL Server down, for example) is reported and
  the rest still run; every step is safe to run again. Each result is recorded as a
  progress event under the step `purge`.

Permissions to check before turning it on: the operator's Vault policy needs `list` and
`delete` on `secret/metadata/<prefix>/*`; the Mongo and SQL admin credentials it already
uses can drop and delete (the onboarding record is removed with the Mongo credentials; the
operator's own registry records in the same collection are kept).

Purging is **irreversible and there is no backup step**. Preview with `dry_run=true` first.

The tenant's SQL login password (`DB_PASSWORD`) is generated from letters,
digits and `_` only: symbols in it were mangled on the way through `sqlcmd -v`
into `CREATE LOGIN`, leaving a login whose password did not match Vault.
