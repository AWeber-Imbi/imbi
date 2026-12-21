#!/bin/bash
set -e

# Imbi container entrypoint
# Validates required environment variables and dispatches to the
# appropriate service command.

IMBI_SERVICE="${IMBI_SERVICE:-all}"

# --------------------------------------------------------------------------
# Environment variable validation
# --------------------------------------------------------------------------

errors=""

require_var() {
    val="${!1:-}"
    if [ -z "$val" ]; then
        errors="${errors}  - $1: $2\n"
    fi
}

require_common_vars() {
    require_var IMBI_AUTH_JWT_SECRET "JWT signing secret for authentication"
}

require_api_vars() {
    require_common_vars
    require_var CLICKHOUSE_URL "ClickHouse connection URL (e.g. clickhouse+http://default:password@clickhouse:8123/imbi)"
    require_var IGGY_URL "Iggy connection URL (e.g. iggy+tcp://iggy:iggy@iggy:8090)"
    require_var IMBI_AUTH_ENCRYPTION_KEY "Fernet encryption key for sensitive data"
}

require_assistant_vars() {
    require_common_vars
}

# Shared with 'all' mode, which seeds IMBI_GATEWAY_API_TOKEN itself.
require_gateway_vars() {
    require_var POSTGRES_URL "PostgreSQL connection URL (e.g. postgresql://user:pass@host/db)"
    require_var CLICKHOUSE_URL "ClickHouse connection URL (e.g. clickhouse+http://default:password@clickhouse:8123/imbi)"
    require_var IGGY_URL "Iggy connection URL (e.g. iggy+tcp://iggy:iggy@iggy:8090)"
    require_var IMBI_AUTH_ENCRYPTION_KEY "Fernet encryption key for sensitive data"
}

require_slackbot_vars() {
    # In development a missing secret is generated per process, so the bot
    # signs tokens that imbi-api rejects and every tool call gets a 401.
    require_common_vars
    require_var SLACK_APP_TOKEN "Slack app-level token for socket mode"
    require_var SLACK_BOT_TOKEN "Slack bot OAuth token"
    # The bot calls its models through imbi-api with this key (#1046).
    require_var IMBI_SLACKBOT_API_TOKEN "API key of the imbi-slackbot service account (bot stays disabled without it)"
    require_var POSTGRES_URL "PostgreSQL connection URL (e.g. postgresql://user:pass@host/db)"
}

require_scheduler_vars() {
    # Postgres holds task definitions and the execution leases; ClickHouse
    # holds run history and is written on every firing.
    require_common_vars
    require_var POSTGRES_URL "PostgreSQL connection URL (e.g. postgresql://user:pass@host/db)"
    require_var CLICKHOUSE_URL "ClickHouse connection URL (e.g. clickhouse+http://default:password@clickhouse:8123/imbi)"
    require_var IGGY_URL "Iggy connection URL (e.g. iggy+tcp://iggy:iggy@iggy:8090)"
    # Its own service account, per ADR 0002: there is no credential store, so
    # these are the only credentials the scheduler can run a task as. Without
    # them every api-target firing resolves no principal and is skipped.
    require_var IMBI_SCHEDULER_SA_CLIENT_ID "Client id of the scheduler's service account"
    require_var IMBI_SCHEDULER_SA_CLIENT_SECRET "Client secret of the scheduler's service account"
    # imbi-api mounts its routes under the path of its *public* URL, while
    # IMBI_INTERNAL_API_URL is a bare origin. The scheduler re-derives that
    # prefix from IMBI_API_URL; unset, every api target requests a path
    # without it and 404s -- including the token request, whose 404 becomes an
    # IdentityError, so every such firing is recorded as skipped.
    require_var IMBI_API_URL "imbi-api's public URL, whose path is its route prefix"
    # And the origin the prefix is joined onto. Its default (localhost:8000) is
    # only ever right in 'all' mode, where imbi-api shares the container; in
    # scheduler mode there is nothing on localhost to reach.
    require_var IMBI_INTERNAL_API_URL "In-cluster origin of imbi-api (e.g. http://imbi-api:8000)"
}

require_workflows_vars() {
    # Postgres holds the runs; the graph is read for permissions, models,
    # and email recipients.
    require_common_vars
    require_var POSTGRES_URL "PostgreSQL connection URL (e.g. postgresql://user:pass@host/db)"
    require_var IMBI_AUTH_ENCRYPTION_KEY "Fernet encryption key (decrypts AI provider credentials)"
    # Deploy and rollback steps call imbi-api as this service account
    # (ADR 0021). Without it every such step fails.
    require_var IMBI_WORKFLOWS_SA_CLIENT_ID "Client id of the workflow engine's service account"
    require_var IMBI_WORKFLOWS_SA_CLIENT_SECRET "Client secret of the workflow engine's service account"
    # Same reasons as for the scheduler: the route prefix comes from
    # IMBI_API_URL, and there is no imbi-api on localhost in this mode.
    require_var IMBI_API_URL "imbi-api's public URL, whose path is its route prefix"
    require_var IMBI_INTERNAL_API_URL "In-cluster origin of imbi-api (e.g. http://imbi-api:8000)"
}

require_pm_vars() {
    # imbi-pm calls imbi-api only, as its own service account (ADR 0040).
    # Without the credential every round fails.
    require_var IMBI_PM_SA_CLIENT_ID "Client id of the imbi-pm service account"
    require_var IMBI_PM_SA_CLIENT_SECRET "Client secret of the imbi-pm service account"
    # Same reasons as for the scheduler: the route prefix comes from
    # IMBI_API_URL, and there is no imbi-api on localhost in this mode.
    require_var IMBI_API_URL "imbi-api's public URL, whose path is its route prefix"
    require_var IMBI_INTERNAL_API_URL "In-cluster origin of imbi-api (e.g. http://imbi-api:8000)"
}

check_errors() {
    if [ -n "$errors" ]; then
        echo "ERROR: Missing required environment variables for $1:" >&2
        printf '%b' "$errors" >&2
        echo "" >&2
        echo "Set the variables above and try again." >&2
        exit 1
    fi
}

# --------------------------------------------------------------------------
# Command dispatch (check before service env validation)
# --------------------------------------------------------------------------

# If a command argument is passed (e.g. "setup"), run it directly
if [ "$1" = "setup" ]; then
    shift
    require_api_vars
    check_errors "setup"
    exec imbi-api setup "$@"
fi

# If an explicit command is passed, run it directly
if [ $# -gt 0 ]; then
    exec "$@"
fi

# --------------------------------------------------------------------------
# Service environment validation
# --------------------------------------------------------------------------

case "$IMBI_SERVICE" in
    all)
        require_common_vars
        require_gateway_vars
        # Slack bot is optional in 'all' mode: it auto-enables only when
        # the SLACK_* tokens are present, so its vars
        # are not required here. The scheduler's service-account credentials
        # are not required either, but for the opposite reason: this mode
        # seeds them itself when the environment does not supply them (see
        # `provision_internal_credentials`).
        ;;
    api)
        require_api_vars
        ;;
    assistant)
        require_assistant_vars
        ;;
    gateway)
        require_gateway_vars
        require_var IMBI_GATEWAY_API_TOKEN "API key of the imbi-gateway service account (every gateway action gets a 401 without it)"
        ;;
    mcp)
        # No required vars currently
        ;;
    scheduler)
        require_scheduler_vars
        ;;
    workflows)
        require_workflows_vars
        ;;
    pm)
        require_pm_vars
        ;;
    slackbot)
        require_slackbot_vars
        ;;
    ui)
        # Caddy only: the UI static files plus the reverse proxy in front of
        # the other services, which it reaches through IMBI_*_UPSTREAM (see
        # the Caddyfile). VITE_API_URL is what the served index.html needs;
        # it is optional here for parity with 'all' mode.
        ;;
    *)
        echo "ERROR: Unknown service '$IMBI_SERVICE'" >&2
        echo "Valid values: all, api, assistant, gateway, mcp, pm, scheduler, slackbot, ui, workflows" >&2
        exit 1
        ;;
esac

check_errors "service '$IMBI_SERVICE'"

# --------------------------------------------------------------------------
# Optional: upload source maps to Sentry
# --------------------------------------------------------------------------
# Runs when SENTRY_AUTH_TOKEN, SENTRY_ORG, and SENTRY_PROJECT are all set.
# SENTRY_RELEASE defaults to unversioned if not provided. The upload runs in
# the background, and a failure only logs: the UI works without it.
# Maps remain in the image; whether they are served is controlled by
# the SERVE_SOURCE_MAPS env var (Caddy returns 404 unless it is "true").

upload_sourcemaps() {
    if [ -z "${SENTRY_AUTH_TOKEN:-}" ] || \
       [ -z "${SENTRY_ORG:-}" ] || \
       [ -z "${SENTRY_PROJECT:-}" ]; then
        return
    fi
    echo "Uploading source maps to Sentry..."
    # Sentry CLI 4 reads SENTRY_ORG, SENTRY_PROJECT, and SENTRY_URL from the
    # environment. The image build already wrote the debug IDs.
    local args="--no-rewrite --no-wait"
    if [ -n "${SENTRY_RELEASE:-}" ]; then
        args="$args --release $SENTRY_RELEASE"
    fi
    # shellcheck disable=SC2086  # $args holds multiple flags; intentional word-splitting
    (sentry sourcemaps upload $args /srv/ui/assets/ &&
        echo "Source maps uploaded." ||
        echo "WARNING: the Sentry source map upload failed" >&2 &)
}

# --------------------------------------------------------------------------
# Optional: upload source maps to PostHog
# --------------------------------------------------------------------------
# Runs when POSTHOG_CLI_API_KEY (a personal API key with
# error_tracking:write) and POSTHOG_CLI_PROJECT_ID are set. POSTHOG_CLI_HOST
# selects the region (default https://us.posthog.com). The image build
# already wrote the chunk ids into the bundles. The upload runs in the
# background so the services start at once, and a failure only logs: the UI
# works without it.

upload_posthog_sourcemaps() {
    # posthog-cli also reads the legacy names POSTHOG_CLI_TOKEN and
    # POSTHOG_CLI_ENV_ID, so accept them here too.
    if [ -z "${POSTHOG_CLI_API_KEY:-${POSTHOG_CLI_TOKEN:-}}" ] || \
       [ -z "${POSTHOG_CLI_PROJECT_ID:-${POSTHOG_CLI_ENV_ID:-}}" ]; then
        return
    fi
    echo "Uploading source maps to PostHog..."
    # The subshell detaches the upload: `wait -n` at the end of this script
    # waits only for the services, and an upload that ends must not stop
    # the container. Without --host, posthog-cli 0.19.0 uses the ingestion
    # host (https://us.i.posthog.com), so give the app host explicitly. The
    # CLI prefers the canonical names even when they are empty, so give it
    # the resolved values under those names.
    (POSTHOG_CLI_API_KEY="${POSTHOG_CLI_API_KEY:-${POSTHOG_CLI_TOKEN:-}}" \
        POSTHOG_CLI_PROJECT_ID="${POSTHOG_CLI_PROJECT_ID:-${POSTHOG_CLI_ENV_ID:-}}" \
        posthog-cli --host "${POSTHOG_CLI_HOST:-https://us.posthog.com}" \
        --no-fail sourcemap upload --directory /srv/ui/assets &)
}

# Only `all` and `ui` modes serve the UI via the bundled Caddy, so only upload
# there. Single-service replicas (api, gateway, mcp, ...) would otherwise
# redundantly re-upload the same maps on every start/restart.
if [ "$IMBI_SERVICE" = "all" ] || [ "$IMBI_SERVICE" = "ui" ]; then
    upload_sourcemaps
    upload_posthog_sourcemaps
fi

# --------------------------------------------------------------------------
# Service startup
# --------------------------------------------------------------------------

# Exec a Python service. When OTEL_TRACES_EXPORTER, OTEL_METRICS_EXPORTER, or
# OTEL_LOGS_EXPORTER names an exporter, run it under opentelemetry-instrument
# so the FastAPI, httpx, MCP, psycopg and redis instrumentations in the image
# load. Exported logs carry every stdlib log record that the service's own
# log levels pass, the same records that go to stdout. Only the OTLP HTTP
# exporter is in the image, so OTEL_EXPORTER_OTLP_PROTOCOL defaults to
# http/protobuf: "otlp" otherwise resolves to the missing gRPC exporter.
# opentelemetry-distro sets every unset signal to "otlp", so an unset signal
# is set to "none" here: only the signals that are configured are exported.
# OTEL_SERVICE_NAME defaults to the command, so each service in 'all' mode
# reports under its own name. The Prometheus exporter binds to localhost by
# default, so OTEL_EXPORTER_PROMETHEUS_HOST defaults to 0.0.0.0 here: a
# scraper outside the container can then read /metrics. imbi-mcp turns off
# the mcp instrumentation: it fails to wrap the streamable HTTP transport
# and logs a warning for every session, and FastMCP traces its own calls.
run_service() {
    if [ "${OTEL_TRACES_EXPORTER:-none}" = "none" ] &&
        [ "${OTEL_METRICS_EXPORTER:-none}" = "none" ] &&
        [ "${OTEL_LOGS_EXPORTER:-none}" = "none" ]; then
        exec "$@"
    fi
    if [ "${OTEL_LOGS_EXPORTER:-none}" != "none" ]; then
        export OTEL_PYTHON_LOGGING_AUTO_INSTRUMENTATION_ENABLED="${OTEL_PYTHON_LOGGING_AUTO_INSTRUMENTATION_ENABLED:-true}"
    fi
    export OTEL_EXPORTER_OTLP_PROTOCOL="${OTEL_EXPORTER_OTLP_PROTOCOL:-http/protobuf}"
    local disabled="${OTEL_PYTHON_DISABLED_INSTRUMENTATIONS:-}"
    if [ "$1" = "imbi-mcp" ]; then
        disabled="${disabled:+$disabled,}mcp"
    fi
    OTEL_TRACES_EXPORTER="${OTEL_TRACES_EXPORTER:-none}" \
        OTEL_METRICS_EXPORTER="${OTEL_METRICS_EXPORTER:-none}" \
        OTEL_LOGS_EXPORTER="${OTEL_LOGS_EXPORTER:-none}" \
        OTEL_EXPORTER_PROMETHEUS_HOST="${OTEL_EXPORTER_PROMETHEUS_HOST:-0.0.0.0}" \
        OTEL_SERVICE_NAME="${OTEL_SERVICE_NAME:-$1}" \
        OTEL_PYTHON_DISABLED_INSTRUMENTATIONS="$disabled" \
        exec opentelemetry-instrument "$@"
}

start_api() {
    echo "Starting imbi-api on :8000..."
    run_service imbi-api serve --host 0.0.0.0 --port 8000 &

    echo "Waiting for imbi-api to become healthy..."
    local attempts=0
    local max_attempts=30
    until python3 -c "
import os
from urllib import parse
import http.client
parsed = parse.urlparse(os.environ.get('IMBI_API_URL', ''))
try:
    conn = http.client.HTTPConnection('localhost', 8000, timeout=2)
    conn.request('GET', f'{parsed.path.removesuffix(\"/\")}/status')
    resp = conn.getresponse()
    exit(0 if resp.status == 200 else 1)
except Exception:
    exit(1)
" 2>/dev/null; do
        attempts=$((attempts + 1))
        if [ "$attempts" -ge "$max_attempts" ]; then
            echo "ERROR: imbi-api did not become healthy after ${max_attempts}s" >&2
            exit 1
        fi
        sleep 1
    done
    echo "imbi-api is healthy"
}

start_assistant() {
    echo "Starting imbi-assistant on :8002..."
    run_service imbi-assistant serve --host 0.0.0.0 --port 8002 &
}

start_gateway() {
    echo "Starting imbi-gateway on :8003..."
    run_service imbi-gateway serve --host 0.0.0.0 --port 8003 &
}

start_mcp() {
    echo "Starting imbi-mcp on :8001..."
    run_service imbi-mcp serve --transport streamable-http --host 0.0.0.0 --port 8001 &
}

start_slackbot() {
    echo "Starting imbi-slackbot on :8004..."
    run_service imbi-slackbot serve --host 0.0.0.0 --port 8004 &
}

start_scheduler() {
    echo "Starting imbi-scheduler on :8005..."
    run_service imbi-scheduler serve --host 0.0.0.0 --port 8005 &
}

start_workflows() {
    echo "Starting imbi-workflows on :8006..."
    run_service imbi-workflows serve --host 0.0.0.0 --port 8006 &
}

start_pm() {
    echo "Starting imbi-pm on :8007..."
    run_service imbi-pm serve --host 0.0.0.0 --port 8007 &
}

start_caddy() {
    echo "Starting caddy reverse proxy on :8080..."
    caddy run --config /etc/caddy/Caddyfile &
}

# 'all' mode only. imbi-scheduler and imbi-gateway authenticate to imbi-api
# as their own service accounts, so both need a credential before they can
# do anything: without one every api-target firing is skipped, and every
# gateway action gets a 401. `setup-service-accounts` seeds whatever the
# environment supplies, so a deployment that already holds these secrets
# keeps them. One that does not gets a pair minted here -- nothing outside
# the container ever needs to know the values, so deriving them is cheaper
# than asking an operator to invent them.
provision_internal_credentials() {
    minted_scheduler=0
    minted_workflows=0
    minted_gateway=0
    minted_assistant=0
    minted_slackbot=0
    # Both halves or neither. Minting on an empty client id alone would
    # overwrite a secret the operator did set, and `setup-service-accounts`
    # seeds what the environment holds -- so the value they meant to be in
    # use would be replaced by a generated one without anything saying so.
    if [ -z "${IMBI_SCHEDULER_SA_CLIENT_ID:-}" ] && \
       [ -z "${IMBI_SCHEDULER_SA_CLIENT_SECRET:-}" ]; then
        # A fixed client_id so a restart re-points the same credential
        # instead of accumulating one node per boot. The secret is derived
        # from IMBI_AUTH_JWT_SECRET, not random: every 'all'-mode replica
        # seeds it at boot, and with a random one the last replica to seed
        # would lock the others out. The JWT secret is shared by every
        # replica, and a holder of it can already mint any token, so
        # deriving from it exposes nothing new.
        export IMBI_SCHEDULER_SA_CLIENT_ID="cc_imbi_scheduler_all_mode"
        IMBI_SCHEDULER_SA_CLIENT_SECRET="$(printf 'imbi-scheduler-all-mode:%s' "$IMBI_AUTH_JWT_SECRET" | sha256sum | cut -d' ' -f1)"
        export IMBI_SCHEDULER_SA_CLIENT_SECRET
        minted_scheduler=1
    elif [ -z "${IMBI_SCHEDULER_SA_CLIENT_ID:-}" ] || \
         [ -z "${IMBI_SCHEDULER_SA_CLIENT_SECRET:-}" ]; then
        echo "ERROR: set IMBI_SCHEDULER_SA_CLIENT_ID and IMBI_SCHEDULER_SA_CLIENT_SECRET together, or neither" >&2
        return 1
    fi
    # The same, for the workflow engine's client credential, with one
    # difference: the secret is derived from IMBI_AUTH_JWT_SECRET, not
    # random. Every 'all'-mode replica seeds it at boot, and with a random
    # one the last replica to seed would lock the others out. The JWT
    # secret is shared by every replica, and a holder of it can already
    # mint any token, so deriving from it exposes nothing new.
    if [ -z "${IMBI_WORKFLOWS_SA_CLIENT_ID:-}" ] && \
       [ -z "${IMBI_WORKFLOWS_SA_CLIENT_SECRET:-}" ]; then
        export IMBI_WORKFLOWS_SA_CLIENT_ID="cc_imbi_workflows_all_mode"
        IMBI_WORKFLOWS_SA_CLIENT_SECRET="$(printf 'imbi-workflows-all-mode:%s' "$IMBI_AUTH_JWT_SECRET" | sha256sum | cut -d' ' -f1)"
        export IMBI_WORKFLOWS_SA_CLIENT_SECRET
        minted_workflows=1
    elif [ -z "${IMBI_WORKFLOWS_SA_CLIENT_ID:-}" ] || \
         [ -z "${IMBI_WORKFLOWS_SA_CLIENT_SECRET:-}" ]; then
        echo "ERROR: set IMBI_WORKFLOWS_SA_CLIENT_ID and IMBI_WORKFLOWS_SA_CLIENT_SECRET together, or neither" >&2
        return 1
    fi
    # The same, for the client credential of imbi-pm (ADR 0040).
    if [ -z "${IMBI_PM_SA_CLIENT_ID:-}" ] && \
       [ -z "${IMBI_PM_SA_CLIENT_SECRET:-}" ]; then
        export IMBI_PM_SA_CLIENT_ID="cc_imbi_pm_all_mode"
        IMBI_PM_SA_CLIENT_SECRET="$(printf 'imbi-pm-all-mode:%s' "$IMBI_AUTH_JWT_SECRET" | sha256sum | cut -d' ' -f1)"
        export IMBI_PM_SA_CLIENT_SECRET
    elif [ -z "${IMBI_PM_SA_CLIENT_ID:-}" ] || \
         [ -z "${IMBI_PM_SA_CLIENT_SECRET:-}" ]; then
        echo "ERROR: set IMBI_PM_SA_CLIENT_ID and IMBI_PM_SA_CLIENT_SECRET together, or neither" >&2
        return 1
    fi
    if [ -z "${IMBI_GATEWAY_API_TOKEN:-}" ]; then
        # A fixed key_id for the same reason as the client_id above: with a
        # random one, `_write_api_key` matches nothing on the next boot and
        # creates another APIKey node, leaving a live unrevoked credential
        # behind per restart. No underscore past the `ik_` prefix -- the
        # token is split on the first two, so one here would land inside
        # the key_id and change where the secret starts. The secret is
        # derived from IMBI_AUTH_JWT_SECRET for the same reason as the
        # scheduler's above, with its own label so the two differ.
        IMBI_GATEWAY_API_TOKEN="ik_imbigatewayallmode_$(printf 'imbi-gateway-all-mode:%s' "$IMBI_AUTH_JWT_SECRET" | sha256sum | cut -d' ' -f1)"
        export IMBI_GATEWAY_API_TOKEN
        minted_gateway=1
    fi
    # The assistant and the Slack bot call their models through imbi-api
    # with these keys (#1046). Fixed key ids and derived secrets for the
    # same reasons as the gateway key above.
    if [ -z "${IMBI_ASSISTANT_API_TOKEN:-}" ]; then
        IMBI_ASSISTANT_API_TOKEN="ik_imbiassistantallmode_$(printf 'imbi-assistant-all-mode:%s' "$IMBI_AUTH_JWT_SECRET" | sha256sum | cut -d' ' -f1)"
        export IMBI_ASSISTANT_API_TOKEN
        minted_assistant=1
    fi
    if [ -z "${IMBI_SLACKBOT_API_TOKEN:-}" ]; then
        IMBI_SLACKBOT_API_TOKEN="ik_imbislackbotallmode_$(printf 'imbi-slackbot-all-mode:%s' "$IMBI_AUTH_JWT_SECRET" | sha256sum | cut -d' ' -f1)"
        export IMBI_SLACKBOT_API_TOKEN
        minted_slackbot=1
    fi
    if imbi-api setup-service-accounts; then
        return 0
    fi
    # The assistant, Slack bot, and imbi-pm accounts are newer than the
    # others. An upgrade that has not run `setup-permissions` has no role
    # for them, and their credential then fails the whole seed. Drop
    # those credentials and seed again: only these services stay off,
    # not the others. Without its credential the assistant stays off,
    # and the Slack bot and imbi-pm do not start. imbi-pm is the newest,
    # so drop it alone first: the others stay on when only it fails.
    # Drop its credential also when the operator supplied it, because an
    # organization account at `imbi-pm` then fails the seed.
    unset IMBI_PM_SA_CLIENT_ID IMBI_PM_SA_CLIENT_SECRET
    echo "WARNING: imbi-pm disabled: could not seed the service accounts with it; see the error above" >&2
    if imbi-api setup-service-accounts; then
        return 0
    fi
    if [ "$minted_assistant" = 1 ] || [ "$minted_slackbot" = 1 ]; then
        if [ "$minted_assistant" = 1 ]; then
            unset IMBI_ASSISTANT_API_TOKEN
            minted_assistant=0
            echo "WARNING: imbi-assistant disabled: could not seed its service account; run 'imbi-api setup' first" >&2
        fi
        if [ "$minted_slackbot" = 1 ]; then
            unset IMBI_SLACKBOT_API_TOKEN
            minted_slackbot=0
            echo "WARNING: imbi-slackbot disabled: could not seed its service account; run 'imbi-api setup' first" >&2
        fi
        if imbi-api setup-service-accounts; then
            return 0
        fi
    fi
    # Seeding failed, so anything minted above authenticates nobody. Drop
    # it rather than hand a service a credential the database has never
    # heard of: "not configured" names the real problem, a 401 does not.
    if [ "$minted_scheduler" = 1 ]; then
        unset IMBI_SCHEDULER_SA_CLIENT_ID IMBI_SCHEDULER_SA_CLIENT_SECRET
    fi
    if [ "$minted_workflows" = 1 ]; then
        unset IMBI_WORKFLOWS_SA_CLIENT_ID IMBI_WORKFLOWS_SA_CLIENT_SECRET
    fi
    if [ "$minted_gateway" = 1 ]; then
        unset IMBI_GATEWAY_API_TOKEN
    fi
    if [ "$minted_assistant" = 1 ]; then
        unset IMBI_ASSISTANT_API_TOKEN
    fi
    if [ "$minted_slackbot" = 1 ]; then
        unset IMBI_SLACKBOT_API_TOKEN
    fi
    return 1
}

case "$IMBI_SERVICE" in
    all)
        # Every service reaches imbi-api through IMBI_INTERNAL_API_URL. Pin
        # the loopback here: imbi-api shares this container.
        export IMBI_INTERNAL_API_URL="${IMBI_INTERNAL_API_URL:-http://localhost:8000}"
        # Before any service starts: imbi-gateway reads IMBI_GATEWAY_API_TOKEN
        # when it handles its first action, and imbi-scheduler its client
        # credential at every firing.
        if provision_internal_credentials; then
            scheduler_configured=1
        else
            scheduler_configured=0
            echo "WARNING: could not seed internal service accounts; run 'imbi-api setup' first" >&2
        fi
        start_api
        start_assistant
        start_gateway
        start_mcp
        # Slack bot is optional in 'all' mode: start it only when its tokens
        # are present (mirroring the validation above). Unconfigured, it would
        # exit immediately and trip the `wait -n` below, tearing down the whole
        # container.
        if [ -n "${SLACK_APP_TOKEN:-}" ] && \
           [ -n "${SLACK_BOT_TOKEN:-}" ] && \
           [ -n "${IMBI_SLACKBOT_API_TOKEN:-}" ]; then
            start_slackbot
        else
            echo "imbi-slackbot disabled (needs SLACK_APP_TOKEN, SLACK_BOT_TOKEN, and IMBI_SLACKBOT_API_TOKEN)"
        fi
        # `provision_internal_credentials` above seeds or adopts the
        # scheduler's service-account credential, so the only case left is
        # one where seeding itself failed. Starting then would leave the
        # scheduler skipping every api-target firing for want of a
        # principal, so it stays out.
        #
        # Seeding is one call for both services, so a bad
        # IMBI_GATEWAY_API_TOKEN holds the scheduler back even when its own
        # credential was fine.
        # Hence the wording: the error above names which one to fix, and
        # claiming the scheduler's credential failed would be wrong.
        if [ "$scheduler_configured" = 1 ]; then
            start_scheduler
            start_workflows
        else
            echo "imbi-scheduler and imbi-workflows disabled (internal service account seeding failed; see the error above)"
        fi
        # Start imbi-pm only with a credential: seeding drops a minted
        # one that it could not seed. Without one it would exit at once
        # and stop the whole container (see the Slack bot above).
        if [ -n "${IMBI_PM_SA_CLIENT_ID:-}" ] && \
           [ -n "${IMBI_PM_SA_CLIENT_SECRET:-}" ]; then
            start_pm
        else
            echo "imbi-pm disabled (its service account was not seeded; see the warning above)"
        fi
        start_caddy
        ;;
    api)
        run_service imbi-api serve --host 0.0.0.0 --port 8000
        ;;
    assistant)
        run_service imbi-assistant serve --host 0.0.0.0 --port 8002
        ;;
    gateway)
        run_service imbi-gateway serve --host 0.0.0.0 --port 8003
        ;;
    mcp)
        run_service imbi-mcp serve --transport streamable-http --host 0.0.0.0 --port 8001
        ;;
    scheduler)
        run_service imbi-scheduler serve --host 0.0.0.0 --port 8005
        ;;
    workflows)
        run_service imbi-workflows serve --host 0.0.0.0 --port 8006
        ;;
    pm)
        run_service imbi-pm serve --host 0.0.0.0 --port 8007
        ;;
    slackbot)
        run_service imbi-slackbot serve --host 0.0.0.0 --port 8004
        ;;
    ui)
        exec caddy run --config /etc/caddy/Caddyfile
        ;;
    *)
        echo "ERROR: Unknown service '$IMBI_SERVICE'" >&2
        echo "Valid values: all, api, assistant, gateway, mcp, pm, scheduler, slackbot, ui, workflows" >&2
        exit 1
        ;;
esac

# When running all services, wait for any child to exit
wait -n
exit $?
