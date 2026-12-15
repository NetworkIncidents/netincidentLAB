#!/usr/bin/env bash
set -euo pipefail

# LABS_DIR must be the SAME absolute path inside and outside this container,
# because containerlab hands bind-mount paths (configs etc.) to the host's Docker
# daemon. docker-compose.yml mounts ${PWD}/labs at ${PWD}/labs for this reason.
: "${LABS_DIR:?LABS_DIR must be set (see docker-compose.yml)}"
mkdir -p "$LABS_DIR"

# --- Built-in labs ----------------------------------------------------------
# Each copied lab gets a marker (.netincidentlab-builtin) holding a hash of the files
# as they were copied. On every start:
#   - missing lab             -> copy it in
#   - unchanged since copied  -> replace it with the image's newer version, so
#                                fixes to built-in labs reach existing installs
#   - edited by the user      -> keep their copy, say a newer one is available
# containerlab's runtime files (clab-*/, .*.clab.yml.bak) are left alone.
MARKER=.netincidentlab-builtin

lab_hash() {
  (cd "$1" && find . -type f \
      ! -name "$MARKER" ! -path './clab-*' ! -name '.*.clab.yml.bak' -print0 \
    | LC_ALL=C sort -z | xargs -0 -r sha256sum | sha256sum | cut -d' ' -f1)
}

for src in /opt/netincidentlab/labs-builtin/*/; do
  name=$(basename "$src")
  dst="$LABS_DIR/$name"
  new=$(lab_hash "$src")

  if [ ! -e "$dst" ]; then
    cp -r "$src" "$dst"
    echo "$new" > "$dst/$MARKER"
    echo "labs: added $name"
    continue
  fi

  cur=$(lab_hash "$dst")
  if [ -f "$dst/$MARKER" ]; then
    was=$(cat "$dst/$MARKER")
  elif [ "$cur" = "$new" ]; then
    was=$cur                      # pre-marker copy that matches: adopt it
  else
    was=""                        # pre-marker copy that differs: can't tell, keep it
  fi

  if [ "$cur" = "$new" ]; then
    [ -f "$dst/$MARKER" ] || echo "$new" > "$dst/$MARKER"
  elif [ -n "$was" ] && [ "$cur" = "$was" ]; then
    find "$dst" -mindepth 1 -maxdepth 1 \
      ! -name 'clab-*' ! -name '.*.clab.yml.bak' -exec rm -rf {} +
    cp -r "$src/." "$dst/"
    echo "$new" > "$dst/$MARKER"
    echo "labs: updated $name to the latest built-in version"
  else
    echo "labs: keeping your edited copy of $name (a newer built-in version is in the image)"
  fi
done

if [ "${OPT_DEMO:-0}" != "1" ] && ! docker info >/dev/null 2>&1; then
  echo "!! Can't reach Docker. Mount /var/run/docker.sock (see docker-compose.yml)." >&2
fi

# --- Which address to listen on ---------------------------------------------
# On Docker's own network (the install script, docker-compose.desktop.yml) the
# container must listen on 0.0.0.0, and `-p 127.0.0.1:8080:8080` keeps it on
# this PC. With host networking (docker-compose.yml on Linux) 0.0.0.0 would be
# every network the PC is on, so there it's loopback. We share the host's PID
# namespace, so /proc/1 is the host's init: same network namespace = host networking.
if [ -z "${HOST:-}" ]; then
  if [ "$(readlink /proc/1/ns/net 2>/dev/null)" = "$(readlink /proc/self/ns/net)" ]; then
    HOST=127.0.0.1
  else
    HOST=0.0.0.0
  fi
  export HOST
fi

echo "Network Incidents Lab $(cat /opt/netincidentlab/VERSION 2>/dev/null || echo dev) → port ${PORT} (listening on ${HOST})"
cd /opt/netincidentlab
exec python -m app
