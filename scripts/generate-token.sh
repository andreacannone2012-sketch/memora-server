#!/usr/bin/env sh
# Genera un token API casuale (256 bit, 64 caratteri esadecimali: facile da copiare sul telefono).
#   ./scripts/generate-token.sh               stampa il token
#   ./scripts/generate-token.sh --write-env   lo scrive in .env (lo crea da .env.example se manca)
set -eu

if command -v openssl >/dev/null 2>&1; then
  TOKEN=$(openssl rand -hex 32)
else
  TOKEN=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')
fi

if [ "${1:-}" = "--write-env" ]; then
  DIR=$(cd "$(dirname "$0")/.." && pwd)
  [ -f "$DIR/.env" ] || cp "$DIR/.env.example" "$DIR/.env"
  if grep -q '^MEMORA_API_TOKEN=' "$DIR/.env"; then
    TMP=$(mktemp)
    awk -v t="$TOKEN" '/^MEMORA_API_TOKEN=/ { print "MEMORA_API_TOKEN=" t; next } { print }' "$DIR/.env" > "$TMP"
    cat "$TMP" > "$DIR/.env" && rm -f "$TMP"
  else
    printf 'MEMORA_API_TOKEN=%s\n' "$TOKEN" >> "$DIR/.env"
  fi
  chmod 600 "$DIR/.env" 2>/dev/null || true
  echo "Token scritto in $DIR/.env"
  echo "Per l'app Android, copialo da lì (campo MEMORA_API_TOKEN): non viene stampato qui."
else
  printf '%s\n' "$TOKEN"
fi
