#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
set -euo pipefail
cd "$(dirname "$0")/.."
source versions.lock
target=${1:-runtime}
case "$target" in postgres|build|test|scanners|sbom|runtime|release-check) ;; *) echo "Unknown build target: $target" >&2; exit 2 ;; esac
trust_args=()
image_tags=(--tag "dugres/${target}:${DUGRES_VERSION}")
build_command=(build)
cache_args=()
if [[ -n "${DUGRES_BUILDKIT_CACHE:-}" ]]; then
  if [[ "$DUGRES_BUILDKIT_CACHE" != /* || "$DUGRES_BUILDKIT_CACHE" == *','* || "$DUGRES_BUILDKIT_CACHE" == *$'\n'* ]]; then
    echo 'DUGRES_BUILDKIT_CACHE must be an absolute path without commas or newlines' >&2
    exit 2
  fi
  build_command=(buildx build --load)
  if [[ -n "${DUGRES_BUILDX_BUILDER:-}" ]]; then
    build_command+=(--builder "$DUGRES_BUILDX_BUILDER")
  fi
  if [[ -f "$DUGRES_BUILDKIT_CACHE/index.json" ]]; then
    cache_args+=(--cache-from "type=local,src=$DUGRES_BUILDKIT_CACHE")
  fi
  cache_args+=(--cache-to "type=local,dest=${DUGRES_BUILDKIT_CACHE}-next,mode=max")
fi
if [[ "$target" == runtime ]]; then
  image_tags+=(--tag "${DUGRES_IMAGE:-dugres/db:${DUGRES_VERSION}}")
fi
if [[ -n "${DUGRES_BUILD_CA:-}" ]]; then
  trust_args=(--secret "id=build_ca,src=$DUGRES_BUILD_CA")
fi
exec env -u DOCKER_HOST -u DOCKER_CONTEXT -u DOCKER_TLS -u DOCKER_TLS_VERIFY -u DOCKER_CERT_PATH \
  docker --host="${DUGRES_DOCKER_SOCKET:-unix:///var/run/docker.sock}" "${build_command[@]}" \
  "${cache_args[@]}" \
  "${trust_args[@]}" \
  --target "$target" \
  --build-arg "BASE_IMAGE=$BASE_IMAGE" \
  --build-arg "PG_VERSION=$PG_VERSION" \
  --build-arg "PG_SHA256=$PG_SHA256" \
  --build-arg "SYFT_VERSION=$SYFT_VERSION" \
  --build-arg "SYFT_LINUX_AMD64_SHA256=$SYFT_LINUX_AMD64_SHA256" \
  --build-arg "SCANCODE_VERSION=$SCANCODE_VERSION" \
  "${image_tags[@]}" .
