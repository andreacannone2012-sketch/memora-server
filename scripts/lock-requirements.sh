#!/usr/bin/env sh
# Genera requirements.lock con gli HASH di ogni pacchetto (serve Docker + Internet).
# Poi:  docker build --build-arg REQUIRE_HASHES=1 -t memora-server:1.0.0 .
set -eu
cd "$(dirname "$0")/.."
docker run --rm -v "$PWD":/w -w /w python:3.12.8-slim-bookworm sh -c '
  pip install --quiet pip-tools &&
  pip-compile --quiet --generate-hashes --allow-unsafe --output-file requirements.lock requirements.txt'
echo "requirements.lock creato."
