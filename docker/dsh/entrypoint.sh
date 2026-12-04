#!/bin/sh
set -eu

: "${HOME:=/home/node/.dsh/workspace}"
: "${DSH_HOME:=/home/node/.dsh}"
: "${DSH_PORT:=3080}"
: "${DSH_HOST:=}"
: "${DSH_TRUSTED_HOSTS:=}"
: "${DSH_PATCH_FILE:=/etc/openharness/cordis.patch.yml}"
DSH_PUBLIC_URL="${DSH_PUBLIC_URL-http://localhost:${DSH_PORT}}"

# Ensure workspace directory exists on fresh or externally-created volumes
mkdir -p "$HOME"

# DSH rejects wildcard hosts (0.0.0.0 / ::). Pick first non-loopback IPv4,
# and gracefully fall back to 127.0.0.1 for --network none offline diagnostics.
if [ -z "$DSH_HOST" ]; then
  DSH_HOST="$(node -e '
    const os = require("os");
    const ifaces = Object.values(os.networkInterfaces()).flat();
    const addr = ifaces.find(v => v && v.family === "IPv4" && !v.internal);
    process.stdout.write(addr ? addr.address : "127.0.0.1");
  ')"
fi

# Launcher flags (--patch) must precede web app flags (--no-open, --host, ...).
launcher_args=""
if [ -n "$DSH_PATCH_FILE" ] && [ -f "$DSH_PATCH_FILE" ]; then
  launcher_args="--patch $DSH_PATCH_FILE"
fi

if [ -n "$DSH_PUBLIC_URL" ]; then
  set -- --public-url "$DSH_PUBLIC_URL" "$@"
fi

old_ifs="$IFS"
IFS=', '
for trusted_host in $DSH_TRUSTED_HOSTS; do
  [ -n "$trusted_host" ] || continue
  set -- "$@" --trusted-host "$trusted_host"
done
IFS="$old_ifs"

# shellcheck disable=SC2086
exec node /app/lib/bin.js web $launcher_args \
  --no-open \
  --host "$DSH_HOST" \
  --port "$DSH_PORT" \
  --trusted-host localhost \
  --trusted-host 127.0.0.1 \
  "$@"
