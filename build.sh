#!/bin/sh
set -eu

cd "$(dirname "$0")"
exec docker --context voidspace build --load \
  --file Dockerfile --tag media-demon "$@" .
