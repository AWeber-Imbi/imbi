#!/usr/bin/env bash
# Lint and render helm/imbi in every service.mode, without a cluster.
#
# Each mode must render with the values that a real install of that
# mode sets. Each standalone mode that calls imbi-api must refuse to
# render when service.internalApiUrl stays at the in-pod loopback.
set -euo pipefail

chart="$(dirname "$0")/../helm/imbi"

values=(
    --set auth.jwtSecret=jwt
    --set auth.encryptionKey=enc
    --set auth.configEncryptionKey=cfg
    --set externalClickhouse.url=clickhouse+http://ch:8123/imbi
    --set externalIggy.url=iggy+tcp://iggy:iggy@iggy:8090
    --set externalPostgresql.url=postgresql://pg:5432/imbi
    --set iggyConnect.apiKey=key
    --set iggyConnect.iggy.address=iggy:8090
    --set iggyConnect.iggy.password=pw
    --set service.publicApiUrl=https://imbi.example.com/api
    --set gateway.serviceAccount.token=ik_1_secret
    --set assistant.anthropicApiKey=sk
    --set slackbot.botToken=xoxb
    --set slackbot.appToken=xapp
)
api=(--set service.internalApiUrl=http://imbi-api:8080)

helm lint --strict "$chart" "${values[@]}"

for mode in all api assistant gateway mcp scheduler slackbot ui workflows; do
    echo "helm-check: render service.mode=$mode"
    helm template imbi "$chart" "${values[@]}" "${api[@]}" \
        --set service.mode="$mode" > /dev/null
done

for mode in assistant gateway mcp scheduler workflows; do
    echo "helm-check: loopback internalApiUrl must fail in $mode"
    if out=$(helm template imbi "$chart" "${values[@]}" \
        --set service.mode="$mode" 2>&1); then
        echo "helm-check: $mode rendered with the loopback internalApiUrl" >&2
        exit 1
    fi
    grep -q "service.internalApiUrl must point at imbi-api" <<< "$out" || {
        echo "$out" >&2
        exit 1
    }
done
