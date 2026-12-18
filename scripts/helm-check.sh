#!/usr/bin/env bash
# Lint and render the Helm charts under helm/, without a cluster.
#
# helm/imbi must render in every service.mode of its values.schema.json,
# with the values that a real install of that mode sets. Each standalone
# mode that calls imbi-api must refuse to render when
# service.internalApiUrl stays at the in-pod loopback.
#
# helm/imbi-harness must render in each pool.mode, and with the egress
# allowlist and proxy on.
set -euo pipefail

helm_dir="$(dirname "$0")/../helm"

chart="$helm_dir/imbi"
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

helm lint --strict "$chart" "${values[@]}"

modes=$(jq -r '.properties.service.properties.mode.enum[]' \
    "$chart/values.schema.json")
for mode in $modes; do
    echo "helm-check: render service.mode=$mode"
    helm template imbi "$chart" "${values[@]}" \
        --set service.internalApiUrl=http://imbi-api:8080 \
        --set service.mode="$mode" > /dev/null
done

for mode in assistant gateway mcp pm scheduler workflows; do
    echo "helm-check: loopback internalApiUrl must fail in $mode"
    if out=$(helm template imbi "$chart" "${values[@]}" \
        --set service.mode="$mode" 2>&1) ||
        ! grep -q "service.internalApiUrl must point at imbi-api" <<< "$out"; then
        echo "helm-check: $mode did not refuse the loopback internalApiUrl" >&2
        echo "$out" >&2
        exit 1
    fi
done

chart="$helm_dir/imbi-harness"
values=(
    --set imbi.apiUrl=http://imbi-api:8000
    --set imbi.mcpUrl=http://imbi-mcp:8001/mcp
    --set poolCredential.clientId=id
    --set poolCredential.clientSecret=secret
)
egress=(
    --set networkPolicy.enabled=true
    --set networkPolicy.manageGlobal=true
    --set networkPolicy.canary=10.0.0.1:5432
    --set networkPolicy.required.imbiApi.namespace=imbi
    --set networkPolicy.required.imbiApi.podSelector.app=imbi-api
    --set networkPolicy.required.imbiMcp.namespace=imbi
    --set networkPolicy.required.imbiMcp.podSelector.app=imbi-mcp
    --set networkPolicy.required.kubeApi.cidr=172.20.0.1/32
    --set egressProxy.enabled=true
    --set egressProxy.secret.existingSecret=proxy
)

helm lint --strict "$chart" "${values[@]}" "${egress[@]}"

for mode in deployment scaledJob; do
    echo "helm-check: render imbi-harness pool.mode=$mode"
    helm template harness "$chart" "${values[@]}" \
        --set pool.mode="$mode" > /dev/null
    helm template harness "$chart" "${values[@]}" "${egress[@]}" \
        --set pool.mode="$mode" > /dev/null
done
