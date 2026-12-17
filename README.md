# SaaS API Starter

A multi-tenant REST API for server-to-server clients such as n8n, a ticketing service or a monitoring backend. Each customer gets a tenant with its own credentials, project quota and request budget. Projects demonstrate the resource lifecycle. This starter targets a single Linux host with a persistent local disk.

## Architecture

```mermaid
flowchart TD
    A[Client] --> B[TLS reverse proxy]
    B --> C[FastAPI validation and bearer authentication]
    C --> D[Tenant rate limit]
    D --> E[Role check and tenant scope]
    E --> F[Projects and audit API]
    F --> G[(SQLite WAL)]
    H[Operator CLI] --> G
```

- **api.py** exposes the HTTP contract and implements the project operations. The token determines the tenant. Clients cannot choose it in the payload.
- **store.py** manages the schema, transactions and credentials. The operator runs this CLI locally. There is no HTTP route for issuing keys.
- **test_api.py** exercises the app against a fresh on-disk database per test.
- **Dockerfile** runs Uvicorn as UID 10001. Use a persistent volume mounted at /data.

## Run with Docker

From the repository root, with Docker installed and port 8000 free, run the following in Bash.

```bash
docker build -t saas-api:local .
docker volume create saas-data
docker run -d --name saas-api --restart unless-stopped \
  --read-only --cap-drop ALL --security-opt no-new-privileges \
  --stop-timeout 30 -v saas-data:/data -p 127.0.0.1:8000:8000 saas-api:local
curl --retry 5 --retry-connrefused -fsS http://127.0.0.1:8000/ready
KEY=$(docker exec saas-api python store.py issue demo writer --quota 1000 --days 90)
```

Keep the key in a secret manager. The command prints it once and the example captures it in a shell variable. Avoid shell tracing. Issue another key for each integration. The quota only applies when creating a tenant.

## Try the API

```bash
BASE=http://127.0.0.1:8000/v1
curl -i "$BASE/projects" -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: noc-0001' \
  -d '{"name":"Network monitoring"}'
curl -sS "$BASE/projects?limit=10" -H "Authorization: Bearer $KEY"
curl -sS "$BASE/audit" -H "Authorization: Bearer $KEY"
```

Open [Swagger UI](http://127.0.0.1:8000/docs) locally or import /openapi.json into an API client. Enter only the raw token in Swagger's Authorize dialog.

| Method and path | Access | Semantics |
| --- | --- | --- |
| POST /v1/projects | writer | Send Idempotency-Key with 8–128 letters, digits, dots, underscores or hyphens. Returns 201. |
| GET /v1/projects | either | Pass next_cursor as after. Limit 1–100, ordered by UUID. Concurrent inserts can appear before the cursor. |
| GET /v1/projects/{id} | either | Returns name, UUID, version and creation time in Unix seconds. |
| PATCH /v1/projects/{id} | writer | Send a JSON name and X-Expected-Version from the latest read. |
| DELETE /v1/projects/{id} | writer | Send X-Expected-Version. Success returns 204. |
| GET /v1/audit | either | Pass the last seq as after. Up to 100 events in ascending order. |

Create retries replay the original response for 24 hours, even after a rename or delete. Choose a fresh key for each new operation. Expired entries are cleaned during later creates. Project names are unique per tenant. The write transaction includes quota checks, state changes, audit entries and replay storage. Rate accounting runs separately and counts failed operations too.

| Status | Client action |
| --- | --- |
| 401 / 403 | Check token validity or request writer access. |
| 404 | Check the ID and tenant. Other tenants' objects also return 404. |
| 409 | Inspect detail for a stale version, duplicate name, quota or replay conflict. Refresh before retrying a change. |
| 422 | Fix the request fields. |
| 429 / 503 | Back off with jitter and honor Retry-After when present. Preserve the create key. |

## Operations

- Rotate by issuing a replacement, updating the client, verifying a read and revoking the old key. List key IDs and UTC expiry with `docker exec saas-api python store.py keys demo`. Run `docker exec saas-api python store.py revoke demo KEY_ID` with the old 16-character ID. Store only the generated high-entropy keys in client secret storage. The server keeps SHA-256 digests.
- Bind to loopback behind a TLS proxy. Cap request bodies at 16 KiB, apply IP limits before authentication, restrict /docs, /redoc, /openapi.json and probes to operators, and redact authorization headers. Keep keys out of browser apps. Interactive users need a separate identity flow.
- TENANT_RPM defaults to 120 requests per tenant per fixed minute, shared across keys. DB_PATH defaults to service.db outside Docker. Use a private directory and umask 077.
- Monitor /live for process health and /ready for database reads. Collect JSON request logs and alert on sustained 429 or 5xx responses, latency, disk usage and backup failures. Audit rows are mutable by database operators. Export them to independent storage when required.
- Back up using SQLite's online backup API. The example below copies a snapshot to the host. Encrypt it and move it off-host. Test restores on an isolated volume with the same image version. Stop all writers before replacing the database and use a clean volume without old WAL files. Reconcile revoked credentials before reopening traffic.

```bash
umask 077
docker exec saas-api python -c 'import sqlite3 as s; s.connect("/data/service.db").backup(s.connect("/data/snapshot.bak"))'
docker cp saas-api:/data/snapshot.bak ./snapshot.bak
python3 -c 'import sqlite3 as s; print(s.connect("file:snapshot.bak?mode=ro",uri=True).execute("PRAGMA integrity_check").fetchone())'
```

## Develop and extend

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt httpx==0.28.1
python -m unittest -v
umask 077
KEY=$(python store.py issue demo writer)
uvicorn api:app --no-access-log
```

For a new resource, add a numbered migration in store.migrate, index tenant and resource ID together, and use scope(key, True) for mutations. Include tenant in every lookup, join and uniqueness constraint. Namespace replay keys per operation when adding another POST. Extend the isolation and concurrency tests before release.

SQLite serializes writes, including rate accounting. Benchmark with your expected traffic before launch. For multiple hosts or high write concurrency, migrate to PostgreSQL with tenant policies, shared rate limiting and coordinated migrations. Keep the HTTP contract and run the same isolation tests. Billing, end-user sign-in and high availability are outside this starter.
