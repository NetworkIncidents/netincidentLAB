#!/bin/sh
# Tests for scripts/install.sh: what a learner sees on computers with something missing.
# Nothing is installed or changed: docker, curl and the system's own details are pretended.
#
#   sh tests/test_install.sh        (Linux or a Mac)
here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
failures=0

fake() { mkdir -p "$tmp/bin"; cat > "$tmp/bin/$1"; chmod +x "$tmp/bin/$1"; }
real_path=$PATH
# what install.sh uses from the system, without its docker
mkdir -p "$tmp/sys"
for c in sh awk sed grep head df cat sleep printf uname tr cut; do
  p=$(command -v "$c") && case "$p" in /*) ln -sf "$p" "$tmp/sys/$c" ;; esac
done

# defaults: a healthy computer. Each test changes some of these.
reset() {
  F_OS=Linux F_ARCH=x86_64 F_DOCKER=running F_VERSION="Docker version 29.0.0" F_MEM=8589934592 F_SEC="[name=seccomp]"
  F_ROOT=/var/lib/docker F_EXISTING="" F_PORT="" F_PULL=0 F_RUN=0 F_DOWN="" F_BUSY=0
  export F_OS F_ARCH F_DOCKER F_VERSION F_MEM F_SEC F_ROOT F_EXISTING F_PORT F_PULL F_RUN F_DOWN F_BUSY
  rm -rf "$tmp/bin"; : > "$tmp/calls"; CALLS=$tmp/calls; export CALLS
  fake uname <<'X'
#!/bin/sh
[ "$1" = -m ] && echo "$F_ARCH" || echo "$F_OS"
X
  fake docker <<'X'
#!/bin/sh
echo "docker $*" >> "$CALLS"
[ "$1" = --version ] && { echo "$F_VERSION"; exit 0; }
if [ "$F_DOCKER" = denied ]; then echo "permission denied while trying to connect" >&2; exit 1; fi
if [ "$F_DOCKER" != running ]; then echo "Cannot connect to the Docker daemon" >&2; exit 1; fi
case "$1" in
  info) case "$*" in *MemTotal*) echo "$F_MEM" ;; *Security*) echo "$F_SEC" ;; *RootDir*) echo "$F_ROOT" ;; *) echo ok ;; esac ;;
  ps) [ -n "$F_EXISTING" ] && echo "$F_EXISTING" ;;
  port) [ -n "$F_PORT" ] && echo "$F_PORT" ;;
  pull) exit "$F_PULL" ;;
  run) exit "$F_RUN" ;;
esac
exit 0
X
  fake sudo <<'X'
#!/bin/sh
echo "sudo $*" >> "$CALLS"
F_DOCKER=running; export F_DOCKER
exec "$@"
X
  fake curl <<'X'
#!/bin/sh
for a in "$@"; do url=$a; done
case "$url" in
  */api/health) exit 0 ;;
  http://127.0.0.1:*) [ "$F_BUSY" = 1 ] && exit 0; exit 7 ;;
esac
for d in $F_DOWN; do case "$url" in *"$d"*) exit 6 ;; esac; done
exit 0
X
  fake nc <<'X'
#!/bin/sh
exit 1
X
  fake sw_vers <<'X'
#!/bin/sh
echo 15.5
X
  fake sysctl <<'X'
#!/bin/sh
echo 17179869184
X
  fake open <<'X'
#!/bin/sh
echo "open $*" >> "$CALLS"
X
}

# run NAME [VAR=value for install.sh...]: runs the installer, output in $out
run() {
  name=$1; shift
  out=$(env PATH="$tmp/bin:$tmp/sys" NETINCIDENTLAB_NO_BROWSER=1 "$@" sh "$here/../scripts/install.sh" 2>&1); code=$?
  bad=
}
has()    { case "$out" in *"$1"*) ;; *) bad="$bad
         missing: $1" ;; esac; }
hasnt()  { case "$out" in *"$1"*) bad="$bad
         shouldn't say: $1" ;; esac; }
ran()    { grep -q -- "$1" "$CALLS" || bad="$bad
         never ran: $1"; }
didnt()  { grep -q -- "$1" "$CALLS" && bad="$bad
         ran: $1"; }
exits()  { [ "$code" = "$1" ] || bad="$bad
         exit code $code, not $1"; }
done_()  { if [ -n "$bad" ]; then failures=$((failures + 1)); echo "  FAIL $name$bad"; echo "$out"
             [ -z "${GITHUB_ACTIONS:-}" ] || echo "::error::install.sh: $name $(echo "$bad" | tr -s "\n " "  ")"   # shown on the run's page
           else echo "  ok   $name"; fi; }

reset; run "everything ready: installs"
has "Docker is running"; has "Network Incidents Lab is running"; hasnt "[x]"; hasnt "Docker has only"; ran "docker run -d --name netincidentlab"; exits 0; done_

reset; rm "$tmp/bin/docker"; run "Linux without Docker"
has "[x]  Docker isn't installed"; has "get.docker.com"; has "docs/install.md"; exits 1; done_

reset; rm "$tmp/bin/docker"; F_OS=Darwin; run "a Mac without Docker"
has "macOS 15.5"; has "16 GB of memory"; has "docker.com/products/docker-desktop"; has "orbstack.dev"; exits 1; done_

reset; F_DOCKER=stopped; run "Linux, Docker stopped"
has "not running"; has "systemctl enable --now docker"; exits 1; done_

reset; F_DOCKER=denied; run "Linux, not in the docker group: uses sudo"
has "uses sudo"; has "Network Incidents Lab is running"; ran "sudo docker"; exits 0; done_

reset; F_ARCH=armv7l; run "a 32-bit processor"
has "isn't supported"; has "64-bit"; exits 1; done_

reset; F_VERSION="podman version 5.0"; run "Podman pretending to be Docker"
has "really Podman"; exits 1; done_

reset; F_SEC="[name=seccomp name=rootless]"; run "rootless Docker"
has "rootless mode"; exits 1; done_

reset; F_ROOT=/var/snap/docker/common/var-lib-docker; run "snap Docker: warns"
has "[!]  This is the snap version"; has "Network Incidents Lab is running"; exits 0; done_

reset; F_MEM=2147483648; run "little memory: warns"
has "[!]  Docker has only 2.0 GB"; has "Network Incidents Lab is running"; exits 0; done_

reset; F_DOWN="ghcr.io quay.io alpinelinux"; run "offline"
has "[x]  Can't reach ghcr.io, quay.io, dl-cdn.alpinelinux.org"; didnt "docker pull"; exits 1; done_

reset; F_DOWN="quay.io"; run "only the labs' server blocked: warns"
has "[!]  Can't reach quay.io"; has "Network Incidents Lab is running"; exits 0; done_

reset; F_PULL=1; F_EXISTING=abc; run "download fails: the old copy stays"
has "[x]  Couldn't download"; didnt "docker rm"; exits 1; done_

reset; F_RUN=1; run "docker run fails"
has "[x]  Docker couldn't start"; has "port is already allocated"; has "install.md#if-something-goes-wrong"; exits 1; done_

reset; F_BUSY=1; run "port taken"
has "Port 8080 is already in use"; has "NETINCIDENTLAB_PORT=8081"; exits 1; done_

reset; F_EXISTING=abc; F_PORT=127.0.0.1:8081; run "update keeps the port it had"
has "updating it"; has "http://localhost:8081"; ran "-p 127.0.0.1:8081:8080"; exits 0; done_

reset; F_EXISTING=abc; F_PORT=127.0.0.1:8081; run "unless told to use another" NETINCIDENTLAB_PORT=8090
ran "-p 127.0.0.1:8090:8080"; exits 0; done_

reset; F_EXISTING=abc; run "check only: changes nothing" NETINCIDENTLAB_CHECK=1
has "Nothing was changed"; hasnt "updating"; didnt "docker pull"; didnt "docker rm"; didnt "docker run"; exits 0; done_

if [ "$failures" -gt 0 ]; then printf '\n%s FAILED\n' "$failures"; exit 1; fi
printf '\nall ok\n'
