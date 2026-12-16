#!/usr/bin/env bash
# Deploy (or redeploy) everything to Modal.
#   1. creates .env from .env.example if missing and fills the generated wiring values
#   2. pushes .env to the Modal secret "news-agent-env"
#   3. deploys backend/app.py (upload page, OCR, jobs, optional n8n form)
# Run again whenever you change .env (e.g. a new API key).
set -euo pipefail
cd "$(dirname "$0")/.."

[ -f .env ] || cp .env.example .env

workspace=$(modal profile current)
set_if_empty() {  # key value
  local k=$1 v=$2
  if ! grep -qE "^$k=.+" .env; then
    if grep -qE "^$k=" .env; then sed -i "s|^$k=.*|$k=$v|" .env; else echo "$k=$v" >> .env; fi
    echo "  set $k"
  fi
}
rand() { python3 -c "import secrets;print(secrets.token_urlsafe($1))"; }

set_if_empty AGENT_SHARED_SECRET "$(rand 32)"
set_if_empty N8N_OWNER_EMAIL "owner@news-agent.local"
set_if_empty N8N_OWNER_PASSWORD "$(rand 18)A1"
set_if_empty API_BASE_URL "https://${workspace}--daily-news-digest.modal.run"
set_if_empty N8N_PUBLIC_URL "https://${workspace}--news-digest.modal.run"

grep -qE "^GEMINI_API_KEY=.+|^OPENROUTER_API_KEY=.+" .env || echo "WARNING: no LLM API key in .env yet; jobs will fail until you add one."

# pass KEY=VALUE pairs directly (no python-dotenv needed); empty values are skipped
mapfile -t kv < <(grep -E '^[A-Z0-9_]+=.+' .env | sed -E 's/^([A-Z0-9_]+)=["\x27]?(.*[^"\x27])["\x27]?$/\1=\2/')
modal secret create news-agent-env "${kv[@]}" --force >/dev/null
echo "secret news-agent-env updated"
modal deploy backend/app.py

link=$(grep -E "^API_BASE_URL=" .env | cut -d= -f2-)
n8n=$(grep -E "^N8N_PUBLIC_URL=" .env | cut -d= -f2-)
echo
echo "Link for your friend : ${link}"
echo "(optional n8n form)  : ${n8n}/form/news-digest"
