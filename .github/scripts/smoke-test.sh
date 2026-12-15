#!/usr/bin/env bash
# Smoke-tests a running Glidepath container (used by CI for both image stages).
# Usage: smoke-test.sh BASE_URL. The container must list localhost in
# GLIDEPATH_ALLOWED_HOSTS. Any failed request fails the script.
set -euo pipefail

base=${1:?usage: smoke-test.sh BASE_URL}

get() { curl -fsS -H 'Host: localhost' "$base$1"; }

# Wait up to 60 seconds for the app to answer (the dev stage migrates first).
for _ in $(seq 60); do
  if get /healthz >/dev/null 2>&1; then break; fi
  sleep 1
done
body=$(get /healthz)
test "$body" = ok || { echo "/healthz returned: $body"; exit 1; }

# A static file the base template always loads...
get /static/glidepath_app/chart.min.js >/dev/null

# ...and every CSS/JS file the login page links to. Fetch the page on its own
# first, so an error page fails here instead of vanishing into the pipeline.
login=$(get /login/)
assets=$(grep -oE '/static/[^"]+\.(css|js)' <<<"$login" | sort -u || true)
for asset in $assets; do
  echo "GET $asset"
  get "$asset" >/dev/null
done

# ALLOWED_HOSTS still applies to the public health check.
code=$(curl -s -o /dev/null -w '%{http_code}' -H 'Host: evil.example' "$base/healthz")
test "$code" = 400 || { echo "foreign Host got HTTP $code, want 400"; exit 1; }

echo "smoke test passed"
