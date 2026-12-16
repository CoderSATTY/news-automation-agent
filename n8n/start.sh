#!/usr/bin/env bash
# Boots n8n inside the Modal container: import + publish the workflow, start n8n, create the owner account.
# The container is stateless: every cold start rebuilds n8n's database from the workflow JSON in the repo.
set -uo pipefail

export N8N_USER_FOLDER=/tmp/n8n
export N8N_PORT=5690                          # internal; Modal sees 5678 only once the form is live (see below)
export N8N_LISTEN_ADDRESS=0.0.0.0
export N8N_PROTOCOL=https
export N8N_HOST="${N8N_PUBLIC_URL#https://}"
export WEBHOOK_URL="${N8N_PUBLIC_URL}/"
export N8N_EDITOR_BASE_URL="${N8N_PUBLIC_URL}/"
export N8N_PROXY_HOPS=1
export N8N_BLOCK_ENV_ACCESS_IN_NODE=false     # the workflow reads API_BASE_URL etc. from the environment
export N8N_PAYLOAD_SIZE_MAX=200                # MB: newspaper PDFs are 10-40 MB each
export N8N_FORMDATA_FILE_SIZE_MAX=200
export N8N_DIAGNOSTICS_ENABLED=false
export N8N_PERSONALIZATION_ENABLED=false
export N8N_VERSION_NOTIFICATIONS_ENABLED=false
export N8N_TEMPLATES_ENABLED=false
export N8N_SECURE_COOKIE=true
export EXECUTIONS_DATA_PRUNE=true
export EXECUTIONS_DATA_MAX_AGE=72
export GENERIC_TIMEZONE=Asia/Kolkata
export TZ=Asia/Kolkata
export N8N_ENCRYPTION_KEY="${AGENT_SHARED_SECRET}"

mkdir -p "$N8N_USER_FOLDER"
WF=/app/n8n/workflows/news-digest.json
WF_ID=$(python3 -c "import json;print(json.load(open('$WF'))['id'])")

n8n import:workflow --input="$WF" >/tmp/n8n-import.log 2>&1 || cat /tmp/n8n-import.log
n8n publish:workflow --id="$WF_ID" >/tmp/n8n-publish.log 2>&1 \
  || n8n update:workflow --id="$WF_ID" --active=true >>/tmp/n8n-publish.log 2>&1 \
  || cat /tmp/n8n-publish.log

n8n start &
N8N_PID=$!
INT="http://127.0.0.1:${N8N_PORT}"

# Wait until the form route is registered (n8n opens its port before triggers are active).
for _ in $(seq 1 240); do
  [ "$(curl -s -o /dev/null -w '%{http_code}' "$INT/form/news-digest")" = "200" ] && break
  kill -0 "$N8N_PID" 2>/dev/null || exit 1
  sleep 1
done

# Owner account, so nobody else can claim the editor. Retried: REST routes load after the port opens.
for _ in $(seq 1 60); do
  out=$(curl -s -X POST "$INT/rest/owner/setup" -H "Content-Type: application/json" \
    -d "{\"email\":\"${N8N_OWNER_EMAIL}\",\"firstName\":\"News\",\"lastName\":\"Agent\",\"password\":\"${N8N_OWNER_PASSWORD}\"}")
  case "$out" in
    *'"data"'*|*"already setup"*) echo "[start] owner account ready"; break ;;
  esac
  sleep 1
done

# Only now expose n8n on the port Modal waits for.
echo "[start] form live, opening port 5678"
exec socat TCP-LISTEN:5678,fork,reuseaddr,bind=0.0.0.0 "TCP:127.0.0.1:${N8N_PORT}"
