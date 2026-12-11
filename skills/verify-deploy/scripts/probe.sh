#!/usr/bin/env bash
# Post-deploy probe, run from OUTSIDE the server.
# Usage: [MCP_URL=https://x/mcp] probe.sh https://host.example [expected_commit_sha] [route ...]
# Checks DNS, TLS validity and expiry, HTTP->HTTPS redirect, /healthz, each route (2xx), the
# reported version/commit, and an MCP initialize on /mcp when present. Exit 2 on any failure.
set -u
CURL_MAX_TIME="${PROBE_MAX_TIME:-20}"   # seconds per request; PROBE_MAX_TIME overrides
url="${1:?usage: probe.sh URL [sha] [routes...]}"; sha="${2:-}"; shift; [ $# -gt 0 ] && shift
host=$(echo "$url" | sed -E 's#https?://([^/:]+).*#\1#')
fail=0; ok(){ echo "PASS  $*"; }; bad(){ echo "FAIL  $*"; fail=1; }

# tmo SECONDS never lets a hung lookup or TLS handshake outlast PROBE_MAX_TIME (perl alarm: no GNU timeout on macOS).
tmo(){ perl -e 'alarm shift; exec @ARGV' "$CURL_MAX_TIME" "$@"; }
tls_port="${PROBE_TLS_PORT:-443}"   # override only for a local test
ip=$(tmo dig +short "$host" 2>/dev/null | tail -1); [ -z "$ip" ] && ip=$(tmo host "$host" 2>/dev/null | awk '/has address/{print $4; exit}')
[ -n "$ip" ] && ok "DNS $host -> $ip" || bad "DNS: $host does not resolve"

exp=$(echo | tmo openssl s_client -servername "$host" -connect "$host:$tls_port" 2>/dev/null | openssl x509 -noout -enddate -subject 2>/dev/null)
if echo "$exp" | grep -q notAfter; then
  echo | tmo openssl s_client -servername "$host" -connect "$host:$tls_port" -verify_return_error >/dev/null 2>&1 \
    && ok "TLS valid ($(echo "$exp" | tr '\n' ' '))" || bad "TLS chain does not verify for $host"
else bad "TLS: no certificate on $host:$tls_port"; fi

# HTTP_URL overrides the plain-HTTP URL to test (default http://HOST/); for a non-standard port or a local test.
http_url="${HTTP_URL:-http://$host/}"
read -r code loc < <(curl --max-time "$CURL_MAX_TIME" -s -o /dev/null -w '%{http_code} %{redirect_url}\n' "$http_url")
loc_host=$(echo "$loc" | sed -nE 's#^https://([^/:?]+).*#\1#p')
case "$code" in
  301|302|307|308)
    if [ "$loc_host" = "$host" ]; then ok "HTTP redirects to HTTPS on the same host ($code -> $loc)"
    else bad "HTTP on :80 redirected ($code) to '${loc:-no Location header}', expected https://$host/..."; fi;;
  *) bad "HTTP on :80 returned $code (expected redirect)";;
esac

# A default server page answers 200 but means the vhost is not routing to the service.
DEFAULT_PAGE='HTTP Server Test Page|Welcome to nginx|Apache2 [A-Za-z ]*Default Page|<title>It works!|Test Page for the (Apache|Nginx)|Welcome to CentOS|Rocky Linux</title>'
url="${url%/}"
origin=$(echo "$url" | sed -E 's#^([a-z]+://[^/]+).*#\1#')
base_path="${url#"$origin"}"   # a service mounted under a path prefix: routes are relative to it
norm(){ local x="${1%%\?*}"; x="${x%%#*}"; [ "${#x}" -gt 1 ] && x="${x%/}"; echo "${x:-/}"; }
for path in /healthz / "$@"; do
  page=$(curl --max-time "$CURL_MAX_TIME" -sL -w '\n%{http_code} %{url_effective}' "$url$path"); crc=$?
  if [ "$crc" -ne 0 ]; then bad "GET $path: curl failed (exit $crc: transfer error, timeout or connection failure)"; continue; fi
  last=$(printf '%s' "$page" | tail -n1); c=${last%% *}; eff=${last#* }
  eff_path="${eff#"$origin"}"
  if ! [[ "$c" =~ ^2 ]]; then bad "GET $path $c"
  elif [[ "$eff" != "$origin"* ]] || [ "$(norm "$eff_path")" != "$(norm "$base_path$path")" ]; then
    bad "route $path: redirected to $eff"
  elif printf '%s' "$page" | grep -qiE "$DEFAULT_PAGE"; then bad "GET $path $c serves the web server's default page, not this service (add a location for it in the vhost)"
  else ok "GET $path $c"; fi
done

body=$(curl --max-time "$CURL_MAX_TIME" -s "$url/healthz" "$url/version" "$url/v1/capabilities" 2>/dev/null)
if echo "$body" | grep -qiE 'stub|mock|fake|placeholder'; then bad "service reports stub/mock/placeholder in its version or capabilities"; fi
if [ -n "$sha" ]; then
  # Only 2xx responses count. The reported commit is a token in a JSON string under a key named exactly commit/
  # sha/revision (or a git_/_sha/_hash variant). Prefix matching is accepted (owner decision: services report short shas) when the
  # shorter side has at least 7 hex characters; the match length is printed.
  if ! [[ "$sha" =~ ^[0-9a-fA-F]{7,}$ ]]; then
    bad "commit: expected sha '$sha' is not at least 7 hex characters"
  else
    found=$(for ep in /healthz /version /v1/capabilities; do
      resp=$(curl --max-time "$CURL_MAX_TIME" -s -w '\n%{http_code}' "$url$ep" 2>/dev/null); crc=$?
      [ "$crc" -eq 0 ] || continue   # an incomplete transfer is no evidence
      rc=$(printf '%s' "$resp" | tail -n1)
      [[ "$rc" =~ ^2 ]] || continue
      printf '%s' "$resp" | sed '$d' | python3 -c '
import json, re, sys
want = sys.argv[1].lower()
KEY = re.compile(r"(git[_-]?)?(commit([_-]?(sha|hash|id))?|sha|revision|rev|git[_-]?hash|vcs[_-]?ref|build[_-]?sha)", re.I)  # whole key only: a checksum field never counts
def strings(o, keyed=False):
    if isinstance(o, str):
        if keyed: yield o
    elif isinstance(o, dict):
        for k, v in o.items(): yield from strings(v, bool(KEY.fullmatch(str(k))))
    elif isinstance(o, list):
        for v in o: yield from strings(v, keyed)
try: doc = json.load(sys.stdin)
except ValueError: sys.exit(0)
for s in strings(doc):
    for tok in re.findall(r"(?<![0-9a-zA-Z])[0-9a-f]{7,40}(?![0-9a-zA-Z])", s.lower()):
        if want.startswith(tok) or tok.startswith(want):
            print(min(len(tok), len(want))); sys.exit(0)
' "$sha"; done | head -1)
    [ -n "$found" ] && ok "commit (matched on ${found}-char prefix)" || bad "commit ${sha:0:7} not reported as a JSON value by a 2xx /healthz,/version,/v1/capabilities"
  fi
fi

# MCP: pass the endpoint explicitly (MCP_URL=https://x.mcp.metabolomics.us/mcp). It often lives on its own host.
if [ -n "${MCP_URL:-}" ]; then
  tmp=$(mktemp)
  mc=$(curl --max-time "$CURL_MAX_TIME" -s -o "$tmp" -w '%{http_code}' -X POST "$MCP_URL" -H 'content-type: application/json' \
    -H 'accept: application/json, text/event-stream' \
    -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"probe","version":"0"}}}'); mcrc=$?
  # Plain JSON or an SSE stream (`data:` lines); the JSON-RPC response must carry result.protocolVersion and result.serverInfo.name.
  if [ "$mcrc" -eq 0 ] && [[ "$mc" =~ ^2 ]] && python3 - "$tmp" <<'PY'
import json, sys
text = open(sys.argv[1], encoding="utf-8", errors="replace").read()
docs = []
try:
    docs.append(json.loads(text))
except ValueError:
    for line in text.splitlines():
        if line.startswith("data:"):
            try:
                docs.append(json.loads(line[5:].strip()))
            except ValueError:
                pass
for d in docs:
    if not (isinstance(d, dict) and d.get("jsonrpc") == "2.0" and d.get("id") == 1 and "error" not in d):
        continue
    r = d.get("result")
    si = r.get("serverInfo") if isinstance(r, dict) else None
    pv = r.get("protocolVersion") if isinstance(r, dict) else None
    # the MCP initialize result carries both: a protocol version and the server's name
    if (isinstance(pv, str) and pv.strip()) and (isinstance(si, dict) and isinstance(si.get("name"), str) and si["name"].strip()):
        sys.exit(0)
sys.exit(1)
PY
  then ok "MCP initialize $MCP_URL ($mc)"
  else bad "MCP $MCP_URL answered $mc without a JSON-RPC initialize result (protocolVersion and serverInfo.name)"; fi
  rm -f "$tmp"
else
  echo "SKIP  MCP not probed: set MCP_URL if this service has an MCP surface (then it is a required check)"
fi

[ $fail = 0 ] && echo "DEPLOY PROBE: all checks passed for $url" || { echo "DEPLOY PROBE: FAILED for $url"; exit 2; }
