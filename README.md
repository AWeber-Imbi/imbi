# Imbi

Imbi is the open-source service catalog that tracks every service's
ownership, deployments, and health, and runs the AI agents and workflows
that fix them.

## Features

### Catalog

- **Service Catalog**: One record for each service and application, with
  its dependencies in a graph (PostgreSQL + Apache AGE)
- **Blueprints**: Metadata schemas that add fields to each project type
- **Ownership**: Organizations and teams own the projects, with roles for
  each organization

### Delivery and quality

- **Releases and Deployments**: Deploy, promote a release to the next
  environment, block a release, and stop a deploy of a commit with failed CI
- **Drift**: See where environments run different code, and which commits
  are not released
- **Scoring and Doctor**: A score for each project from scoring policies,
  and checks that find problems and offer fixes
- **Operations Log and SBOM**: A record of changes, and the software
  components of each release, in ClickHouse

### Agents and automation

- **AI Agents**: Agents that do work against your projects in agent tasks.
  Each task has a budget and an event log, and asks a person for feedback
  and approvals. Tasks run in Kubernetes runner pools that you deploy
- **Workflows**: Graphs of steps (deploy, rollback, agent task, decision,
  script, email, wait) that start manually, on a schedule, or from a webhook
- **Scheduled Tasks**: Cron, interval, and one-shot triggers that call the
  API or the gateway as a service account, with run history in ClickHouse
- **Prompts, AI Models, and Secrets**: Versioned prompts, a model catalog
  for each organization, and short-lived secrets for agents
- **AI Assistant, MCP Server, and Slack Bot**: Ask about the catalog in the
  UI, from MCP clients, and from Slack

### Platform

- **Integrations**: Plugins for GitHub, PagerDuty, PostHog, Grafana, SonarQube,
  Sentry, AWS, Logz.io, Google, OIDC providers, Anthropic, and OpenAI
- **Webhook Gateway**: Receives events and runs actions from webhook rules
- **Authentication**: OAuth2/OIDC (Google, GitHub, Keycloak) + local auth

## Architecture

```
                          +--------------------+
                          |       Caddy        |
                          |   reverse proxy    |
                          +--------------------+
                                     |
   +---------+-------------+---------+----+-----------+-------------+
   |         |             |              |           |             |
imbi-ui   imbi-api  imbi-assistant  imbi-gateway   imbi-mcp  imbi-scheduler
(React)  (FastAPI)    (FastAPI)      (FastAPI)    (FastMCP)    (FastAPI)
   |         |             |              |           |             |
   +---------+-------------+---------+----+-----------+-------------+
                                     |
                                imbi-common
                          (shared Python library)
                                     |
                         +-----------------------+
                         |                       |
                 PostgreSQL + AGE           ClickHouse
                 (graph database)           (analytics)
```

`imbi-slackbot` runs alongside these, connecting out to Slack over socket
mode rather than being proxied. `imbi-workflows`, the workflow engine, also
has no public route. `imbi-harness`, the agent runner, is not in this
image: it has its own image and Helm chart (`helm/imbi-harness`).

All services run behind [Caddy](https://caddyserver.com/), a powerful and
extensible reverse proxy with automatic HTTPS. The Docker image packages
everything into a single deployable unit that can run all services together
or scale out individual components.

## Quick Start

### Prerequisites

- [Docker](https://docs.docker.com/get-docker/)
- [moon](https://moonrepo.dev) (task runner)

### Running with Docker Compose

The included `compose.yaml` starts Imbi and all backing services:

```bash
# Build and start everything
docker compose up --build -d

# Run initial setup (create admin user, seed permissions)
docker compose exec -it imbi imbi-api setup

# View logs
docker compose logs -f imbi
```

Once running, Imbi is available at **http://localhost:8080** — the only
service published on a fixed host port:

| Service | URL                   | Description                           |
| ------- | --------------------- | ------------------------------------- |
| Imbi    | http://localhost:8080 | Main application (UI + API via Caddy) |

The backing services are exposed on **ephemeral** host ports (assigned by
Docker) to avoid collisions. Find a service's mapped port with
`docker compose port <service> <container-port>`:

| Service    | Container port | Description                                                     |
| ---------- | -------------- | --------------------------------------------------------------- |
| PostgreSQL | 5432           | Graph database (Apache AGE); user `postgres`, password `secret` |
| ClickHouse | 8123           | Analytics database HTTP interface                               |
| Iggy       | 8090           | Apache Iggy message streaming (TCP); user `iggy`, password `iggy` |
| Iggy connect | 8081         | Iggy connectors runtime, draining each stream into ClickHouse   |
| Mailpit    | 8025           | Email testing UI (captures all outbound email)                  |
| Ministack  | 4566           | S3-compatible object storage                                    |

The `iggy` service sets `IGGY_SYSTEM_SHARDING_PIN_CORES=false`. Iggy pins
each shard's memory to a NUMA node by default, which Docker Desktop does
not allow — without the flag the server aborts at boot with
`MemoryAffinityFailed … BindingFailed` for every shard. It also needs
`seccomp:unconfined`, since the runtime is built on `io_uring`.

### UI Development with Docker Compose

You can use Docker Compose to run the full backend stack while developing
the UI locally with hot-reload:

```bash
# 1. Start the backend services
docker compose up --build -d

# 2. Run initial setup (first time only — creates admin user, seeds permissions)
docker compose exec -it imbi imbi-api setup

# 3. In the ui/ directory, point the dev proxy at the local backend
cd ui
echo 'VITE_API_URL=http://localhost:8080/api' > .env.local
npm install
npm run dev
```

The Vite dev server starts on http://localhost:5173 and proxies `/api`
requests to the Caddy reverse proxy at `:8080`, which routes them to the
appropriate backend service.

Useful services during UI development:

| Service        | URL                   | Use                                   |
| -------------- | --------------------- | ------------------------------------- |
| UI (dev)       | http://localhost:5173 | Vite dev server with hot-reload       |
| Imbi (backend) | http://localhost:8080 | Full app via Caddy (API + bundled UI) |

Mailpit (email) and PostgreSQL (graph data) are reachable on the ephemeral
host ports reported by `docker compose port <service> <container-port>`
(see the table above) for inspecting state during development.

### Python Development

The repository is a [uv workspace](https://docs.astral.sh/uv/concepts/projects/workspaces/):
every library, app, and plugin is a workspace member sharing one
lockfile and one virtualenv. [moon](https://moonrepo.dev) is the task
runner — it owns the lint/format/typecheck/test/build/docs tasks and
downloads its toolchains (node, npm) on first use.

Development prerequisites:

- [moon](https://moonrepo.dev/docs/install) — the version is pinned in
  `.prototools` ([proto](https://moonrepo.dev/proto) users get it
  automatically)
- [uv](https://docs.astral.sh/uv/) — provisions Python 3.14 and the
  shared `.venv`
- [Docker](https://docs.docker.com/get-docker/) — backing services for
  the test suite

```bash
moon run root:setup             # uv sync + pre-commit hooks
moon run root:coverage          # full suite (single session, aggregate coverage)
moon run api:test               # one member's suite in isolation
uv run --env-file .env.test pytest apps/api/tests/endpoints/test_projects.py  # a single suite or file
moon run :lint :typecheck :format   # ruff + basedpyright across every project
uv run pre-commit run --all-files   # reformat (ruff + tombi, write mode)
```

`moon run <member>:test` boots the backing services and writes `.env.test`
first; run `moon run root:services` yourself before invoking `pytest`
directly. `moon query tasks` lists every available task.

### Running the Docker Image

```bash
# Run all services (default)
docker run -p 8080:8080 \
  -e CLICKHOUSE_URL=clickhouse+http://default:password@clickhouse:8123/imbi \
  -e POSTGRES_URL=postgresql://postgres:secret@postgres/imbi \
  -e IMBI_AUTH_JWT_SECRET=your-secret-here \
  -e IMBI_AUTH_ENCRYPTION_KEY=your-encryption-key \
  -e IMBI_API_URL=http://localhost:8080/api \
  -e VITE_API_URL=http://localhost:8080/api \
  ghcr.io/aweber-imbi/imbi:latest

# Run a specific service only
docker run -e IMBI_SERVICE=api ...
docker run -e IMBI_SERVICE=assistant ...
docker run -e IMBI_SERVICE=gateway ...
docker run -e IMBI_SERVICE=mcp ...
docker run -e IMBI_SERVICE=slackbot ...
docker run -e IMBI_SERVICE=scheduler ...   # also needs the vars below
docker run -e IMBI_SERVICE=workflows ...   # IMBI_WORKFLOWS_SA_CLIENT_ID/_SECRET
docker run -e IMBI_SERVICE=ui ...          # Caddy only; set IMBI_*_UPSTREAM

# Run initial setup (create admin user, seed permissions)
docker run -it \
  -e CLICKHOUSE_URL=clickhouse+http://default:password@clickhouse:8123/imbi \
  -e IMBI_AUTH_JWT_SECRET=your-secret-here \
  -e IMBI_AUTH_ENCRYPTION_KEY=your-encryption-key \
  ghcr.io/aweber-imbi/imbi:latest setup
```

### Deploying with Helm

```bash
helm install imbi helm/imbi \
  --set auth.jwtSecret=your-secret \
  --set auth.encryptionKey=your-key
```

See [Helm chart documentation](helm/imbi/README.md) for full configuration.

## Building

### Prerequisites

- [moon](https://moonrepo.dev/docs/install)
- [Docker](https://docs.docker.com/get-docker/)

### Build Commands

```bash
# Build the production Docker image
moon run root:image
```

## Environment Variables

### Required

| Variable                          | Description                                                                     | Services  |
| --------------------------------- | ------------------------------------------------------------------------------- | --------- |
| `CLICKHOUSE_URL`                  | ClickHouse connection URL                                                       | all       |
| `IGGY_URL`                        | Iggy connection URL                                                             | all       |
| `IMBI_AUTH_JWT_SECRET`            | JWT signing secret                                                              | all       |
| `IMBI_AUTH_ENCRYPTION_KEY`        | Fernet encryption key                                                           | all       |
| `IMBI_INTERNAL_API_URL`           | Bare origin the scheduler connects to imbi-api on (e.g. `http://imbi-api:8000`) | scheduler |
| `IMBI_SCHEDULER_SA_CLIENT_ID`     | Client id of the scheduler's service account                                    | scheduler |
| `IMBI_SCHEDULER_SA_CLIENT_SECRET` | Client secret of the scheduler's service account                                | scheduler |
| `POSTGRES_URL`                    | PostgreSQL connection URL                                                       | all       |

In `all` mode the scheduler is optional: without the service-account
credentials it is simply not started. In `scheduler` mode they are required —
the account is not seeded, so create a service account in the UI, grant it the
`scheduled_task:*` permissions plus whatever its tasks need, and issue it a
client credential. See
[Scheduler configuration](docs/scheduler/configuration.md).

### Optional

| Variable                             | Description                                                                                                                                           | Default                 |
| ------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------- |
| `IMBI_SERVICE`                       | Service to run (`all`, `api`, `assistant`, `gateway`, `mcp`, `pm`, `scheduler`, `slackbot`, `ui`, `workflows`)                                        | `all`                   |
| `IMBI_<SERVICE>_UPSTREAM`            | `ui` mode only: host:port Caddy proxies to for `API`, `MCP`, `ASSISTANT`, `GATEWAY`, `SCHEDULER`                                                       | `127.0.0.1:<port>`      |
| `IMBI_API_URL`                       | Public URL of the API, including the path prefix it is mounted under (e.g. `http://localhost:8080/api`); needed when serving behind the bundled Caddy | -                       |
| `VITE_API_URL`                       | Same value as `IMBI_API_URL`; injected into the UI at serve time                                                                                      | -                       |
| `ANTHROPIC_API_KEY`                  | Anthropic API key for assistant                                                                                                                       | -                       |
| `IMBI_ASSISTANT_ENABLED`             | Enable the AI assistant                                                                                                                               | `false`                 |
| `IMBI_EMAIL_ENABLED`                 | Enable email notifications                                                                                                                            | `false`                 |
| `IMBI_EMAIL_SMTP_HOST`               | SMTP server host                                                                                                                                      | `localhost`             |
| `IMBI_EMAIL_SMTP_PORT`               | SMTP server port                                                                                                                                      | `587`                   |
| `IMBI_EMAIL_SMTP_USE_TLS`            | Use TLS for SMTP                                                                                                                                      | `true`                  |
| `ENVIRONMENT`                        | Runtime environment; anything other than `development` requires the auth and config encryption keys                                                   | `development`           |
| `IMBI_IGGY_CONNECTORS_API_KEYS`      | Bearer keys the Iggy connectors runtime authenticates with, comma-separated; read by imbi-api only. Unset, that endpoint answers 503                   | -                       |
| `IMBI_SCHEDULER_API_PREFIX`          | Path the scheduler mounts its routes under (`/status` is never prefixed)                                                                              | `/api`                  |
| `IMBI_SCHEDULER_SCHEMA`              | Postgres schema holding task definitions                                                                                                              | `scheduler`             |
| `IMBI_GATEWAY_URL`                   | imbi-gateway base URL for `gateway` targets                                                                                                           | `http://localhost:8003` |
| `IMBI_SCHEDULER_MAX_CONCURRENT_RUNS` | Per-process ceiling on runs in flight                                                                                                                 | `20`                    |
| `IMBI_SCHEDULER_POLL_INTERVAL`       | Upper bound in seconds on the trigger loop's sleep                                                                                                    | `30`                    |

The scheduler has more settings than these; see
[Scheduler configuration](docs/scheduler/configuration.md) for the full set.

## Project Structure

The repository is a monorepo organized as a uv workspace. Every Python
package publishes its own distribution; the root `imbi` package is a
meta-distribution that installs the whole platform.

```
imbi/
├── libraries/
│   └── common/        # imbi-common — shared library (imbi.common)
│       └── {pyproject.toml, src/, tests/}   # every member carries its own tests
├── apps/
│   ├── api/           # imbi-api — core REST API (imbi.api)
│   ├── assistant/     # imbi-assistant — AI assistant (imbi.assistant)
│   ├── gateway/       # imbi-gateway — webhook gateway (imbi.gateway)
│   ├── harness/       # imbi-harness — agent runner and executor
│   │                  #   (imbi.harness)
│   ├── mcp/           # imbi-mcp — MCP server (imbi.mcp)
│   ├── pm/            # imbi-pm — PM agent service (imbi.pm)
│   ├── scheduler/     # imbi-scheduler — scheduled task triggering
│   │                  #   (imbi.scheduler)
│   ├── slackbot/      # imbi-slackbot — Slack bot (imbi.slackbot)
│   └── workflows/     # imbi-workflows — workflow engine (imbi.workflows)
├── plugins/           # imbi-plugin-* — first-party plugins (imbi.plugins.*)
│   ├── anthropic/  aws/  github/  google/  grafana/  logzio/  oidc/
│   ├── openai/  pagerduty/  posthog/  sentry/  sonarqube/
├── ui/                # React frontend (npm, not a uv member)
├── docs/              # unified Zensical site
├── pyproject.toml     # workspace root + the `imbi` meta-package
├── container/         # Dockerfile, Caddyfile, and entrypoint.sh for
│                      #   the production image
├── compose.yaml       # Local run of the production image
├── compose.ci.yaml    # Backing services for the test suites
├── helm/imbi/         # Helm chart for Kubernetes deployment
└── .moon/ + moon.yml  # moon task runner configuration (lint/test/build/…)
```

## Documentation

Full documentation is available at
[aweber-imbi.github.io/imbi](https://aweber-imbi.github.io/imbi/) and
covers installation, configuration, administration, and usage.

## License

BSD 3-Clause License. See [LICENSE](LICENSE) for details.
