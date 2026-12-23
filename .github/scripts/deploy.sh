#!/usr/bin/env bash
# Executed on the VM. Only the deployment archive travels over stdin.
set -euo pipefail
umask 077
bundle="$(mktemp -d)"
trap 'rm -rf -- "$bundle"' EXIT
tar -xf - -C "$bundle" token username image papyrus.env

export DOCKER_CONFIG="$bundle/docker"
mkdir "$DOCKER_CONFIG"
image="$(cat "$bundle/image")"
docker login ghcr.io -u "$(cat "$bundle/username")" --password-stdin < "$bundle/token"
docker pull "$image"
install -m 600 "$bundle/papyrus.env" "$HOME/.papyrus.env"
docker rm -f papyrus || true
docker run -d \
  --name papyrus \
  --restart=always \
  --network=host \
  --env-file="$HOME/.papyrus.env" \
  "$image"
docker image prune -f
