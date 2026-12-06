#!/usr/bin/env bash
# Riproduce ESATTAMENTE il contratto dell'app Android:
#   POST /api/v1/lessons, Bearer, Idempotency-Key, multipart con 'metadata' (JSON) poi 'audio',
#   Transfer-Encoding: chunked (nessun Content-Length), boundary Memora-<uuid>.
#
# Uso:   MEMORA_API_TOKEN=... ./scripts/test-upload.sh <BASE_URL> [file_audio]
#        (il token viene letto anche da .env). Esempi:
#        ./scripts/test-upload.sh http://127.0.0.1:8080
#        ./scripts/test-upload.sh https://memora.tuo-tailnet.ts.net registrazione.m4a
# Senza file_audio genera 1 MiB casuale (SIZE_MB=n per cambiare). VERBOSE=1 mostra gli header inviati.
set -euo pipefail

BASE_URL=${1:?Uso: $0 <BASE_URL> [file_audio]}
BASE_URL=${BASE_URL%/}
AUDIO=${2:-}
DIR=$(cd "$(dirname "$0")/.." && pwd)

TOKEN=${MEMORA_API_TOKEN:-}
if [ -z "$TOKEN" ] && [ -f "$DIR/.env" ]; then
  TOKEN=$(grep -E '^MEMORA_API_TOKEN=' "$DIR/.env" | head -n1 | cut -d= -f2-)
fi
[ -n "$TOKEN" ] || { echo "Manca MEMORA_API_TOKEN (variabile d'ambiente o .env)"; exit 2; }

WORK=$(mktemp -d); trap 'rm -rf "$WORK"' EXIT
if [ -z "$AUDIO" ]; then
  AUDIO="$WORK/test.m4a"
  head -c $(( ${SIZE_MB:-1} * 1024 * 1024 )) /dev/urandom > "$AUDIO"
fi
[ -f "$AUDIO" ] || { echo "File audio non trovato: $AUDIO"; exit 2; }

if [ -r /proc/sys/kernel/random/uuid ]; then ID=$(cat /proc/sys/kernel/random/uuid)
elif command -v uuidgen >/dev/null 2>&1; then ID=$(uuidgen | tr 'A-Z' 'a-z')
else ID=$(python3 -c 'import uuid;print(uuid.uuid4())'); fi

SIZE=$(wc -c < "$AUDIO" | tr -d ' ')
NOW=$(( $(date +%s) * 1000 ))
BOUNDARY="Memora-$(cat /proc/sys/kernel/random/uuid 2>/dev/null || echo "$ID")"
CRLF=$'\r\n'
CURL_V=(); [ "${VERBOSE:-0}" = 1 ] && CURL_V=(-v)

send() { # $1 = titolo
  local title="$1" meta
  meta=$(printf '{"id":"%s","title":"%s","subject":"Test","notes":"inviato da test-upload.sh","createdAt":%s,"startedAt":%s,"durationMs":5421000,"audioFileName":"%s.m4a","audioSizeBytes":%s,"bookmarks":[{"positionMs":125000,"createdAt":%s,"note":""}]}' \
    "$ID" "$title" "$NOW" "$NOW" "$ID" "$SIZE" "$NOW")
  {
    printf -- '--%s%sContent-Disposition: form-data; name="metadata"%sContent-Type: application/json; charset=utf-8%s%s%s' \
      "$BOUNDARY" "$CRLF" "$CRLF" "$CRLF" "$CRLF" "$meta"
    printf '%s--%s%sContent-Disposition: form-data; name="audio"; filename="%s.m4a"%sContent-Type: audio/mp4%s%s' \
      "$CRLF" "$BOUNDARY" "$CRLF" "$ID" "$CRLF" "$CRLF" "$CRLF"
    cat "$AUDIO"
    printf '%s--%s--%s' "$CRLF" "$BOUNDARY" "$CRLF"
  } | curl -sS "${CURL_V[@]}" -o "$WORK/out.json" -w '%{http_code}' \
      -X POST -T - "$BASE_URL/api/v1/lessons" \
      -H "Authorization: Bearer $TOKEN" \
      -H "Idempotency-Key: $ID" \
      -H "Content-Type: multipart/form-data; boundary=$BOUNDARY" \
      -H "Transfer-Encoding: chunked" \
      -H "Expect:" 2>"$WORK/err.txt" || { cat "$WORK/err.txt" >&2; echo 000; }
}

fail() { echo "FALLITO: $*"; echo "Risposta: $(cat "$WORK/out.json" 2>/dev/null)"; exit 1; }

echo "== Salute"
H=$(curl -sS -o "$WORK/h.json" -w '%{http_code}' "$BASE_URL/api/v1/health") || fail "server non raggiungibile ($BASE_URL)"
[ "$H" = 200 ] || fail "health ha risposto $H"; echo "   $(cat "$WORK/h.json")"

echo "== 1) Nuova lezione $ID (${SIZE} byte) -> atteso 201"
S=$(send "Test upload")
[ "$S" = 201 ] || fail "atteso 201, ricevuto $S"; echo "   201 $(cat "$WORK/out.json")"

echo "== 2) Stesso id, titolo cambiato -> atteso 200 (aggiorna solo i metadati)"
S=$(send "Test upload (titolo modificato)")
[ "$S" = 200 ] || fail "atteso 200, ricevuto $S"; echo "   200 $(cat "$WORK/out.json")"

echo "== 3) La lezione compare nell'elenco"
curl -sS -H "Authorization: Bearer $TOKEN" "$BASE_URL/api/v1/lessons?limit=5" -o "$WORK/list.json"
grep -q "$ID" "$WORK/list.json" || fail "lezione non trovata in GET /api/v1/lessons"
echo "   trovata"

echo "== 4) Token sbagliato -> atteso 401"
C=$(curl -sS -o /dev/null -w '%{http_code}' -H "Authorization: Bearer sbagliato" "$BASE_URL/api/v1/lessons")
[ "$C" = 401 ] || fail "atteso 401, ricevuto $C"; echo "   401"

echo; echo "TUTTO OK"
