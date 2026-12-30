#!/bin/bash
# A closed network: the setup in containers that cannot reach the internet, with the committed code.
#
#   .claude/skills/verify-ml-setup/scripts/closed.sh [scenario...]     # mirrors none
#
# mirrors: a new Debian whose only way out is a proxy with a certificate authority of its own. It lets through the packages of
#   the distribution and mirrors under *.mirror.example; astral.sh, claude.ai, chatgpt.com, github.com, nodejs.org, npmjs.org
#   and pypi.org are closed. Set up as README, "Closed networks", says: everything is installed, both agents and StateM too.
# none: a machine with the programs and no network at all: native is installed without what it cannot download, a switch to
#   classic is refused and changes nothing, and with those parts unticked nothing is missing.
# Needs Docker (DOCKER_CONTEXT picks one) and timeout (coreutils). The scenarios run side by side. Evidence goes to /tmp/verify-ml-setup/<time>-closed/
# and stays. The containers, the network and the images this run downloaded are removed at the end.
set -u
REPO=$(cd "$(dirname "$0")/../../../.." && pwd)
EVIDENCE=/tmp/verify-ml-setup/$(date +%Y%m%d-%H%M%S)-closed
RUN=mlclosed$$
GATE=mitmproxy/mitmproxy:12.1.1
[ $# -gt 0 ] || set -- mirrors none
for scenario in "$@"; do case $scenario in mirrors|none) ;; *) echo "unknown scenario $scenario: mirrors or none" >&2; exit 2 ;; esac; done
command -v timeout >/dev/null || { echo "timeout is missing (macOS: brew install coreutils)" >&2; exit 2; }
docker() { timeout --foreground 1500 docker "$@"; }  # less than the containers live
timeout 30 docker info >/dev/null 2>&1 || { echo "Docker does not answer" >&2; exit 2; }
mkdir -p "$EVIDENCE"
STAND=$(mktemp -d /tmp/ml-setup-stand.XXXXXX)
downloaded=()

cleanup() {
  # Only what this run created.
  docker ps -aq --filter "name=^$RUN-" | while read -r container; do docker rm -f "$container" >/dev/null; done
  docker network rm "$RUN-in" >/dev/null 2>&1
  for image in ${downloaded[@]+"${downloaded[@]}"}; do docker image rm "$image" >/dev/null 2>&1; done
  rm -rf "$STAND"
  echo "cleanup: containers $RUN-*, their network and the downloaded images (${downloaded[*]-none}) removed; evidence in $EVIDENCE"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

image() {
  docker image inspect "$1" >/dev/null 2>&1 && return 0
  downloaded+=("$1")  # before the download: one that is interrupted may still leave the image
  docker pull --quiet "$1" >/dev/null
}

commit=$(git -C "$REPO" rev-parse HEAD)
mkdir "$STAND/www"
git init --quiet --bare "$STAND/www/ml-setup.git" || exit 1
(cd "$STAND/www/ml-setup.git" && git fetch --quiet --no-tags "$REPO" HEAD:refs/heads/main &&
  git symbolic-ref HEAD refs/heads/main && git tag v99.0.0 "$commit" && git repack -adq && git update-server-info) || exit 1

# The proxy: the mirrors a workplace would have, each in front of the real server, and nothing else.
cat > "$STAND/gate.py" <<'GATE'
import re

from mitmproxy import http

MIRRORS = {
    "npm.mirror.example": ("registry.npmjs.org", ""),
    "pypi.mirror.example": ("pypi.org", ""),
    "files.mirror.example": ("files.pythonhosted.org", ""),
    "node.mirror.example": ("nodejs.org", "/dist"),
    "python.mirror.example": ("github.com", "/astral-sh/python-build-standalone/releases/download"),
    "assets.mirror.example": ("release-assets.githubusercontent.com", ""),
    "git.mirror.example": ("github.com", ""),
    "browsers.mirror.example": ("cdn.playwright.dev", ""),
    "storage.mirror.example": ("storage.googleapis.com", ""),
}
OPEN = re.compile(r"(?:.*\.)?debian\.org")


def request(flow: http.HTTPFlow) -> None:
    host = flow.request.pretty_host
    if host == "git.mirror.example" and flow.request.path.startswith("/ml-setup.git/"):
        flow.request.scheme, flow.request.host, flow.request.port = "http", "127.0.0.1", 8000
    elif host in MIRRORS:
        name, folder = MIRRORS[host]
        flow.request.scheme, flow.request.host, flow.request.port = "https", name, 443
        flow.request.host_header = name
        flow.request.path = folder + flow.request.path
        flow.metadata["mirror"] = host
    elif not OPEN.fullmatch(host):
        print(f"closed: {host}", flush=True)
        flow.response = http.Response.make(403, b"closed by the workplace\n")


def response(flow: http.HTTPFlow) -> None:
    # A mirror names itself: what it hands on must not lead to a closed address.
    if "location" in flow.response.headers:
        flow.response.headers["location"] = flow.response.headers["location"].replace(
            "https://release-assets.githubusercontent.com/", "https://assets.mirror.example/").replace(
            "https://storage.googleapis.com/", "https://storage.mirror.example/")
    if flow.metadata.get("mirror") == "pypi.mirror.example":
        flow.response.text = flow.response.text.replace("https://files.pythonhosted.org/", "https://files.mirror.example/")
GATE

ALL='"language":"en","agents":["claude","codex"],"name":"Ann","personal_email":"a@example.org","github":"skip"'
echo "{$ALL}" > "$STAND/answers.json"
echo "{$ALL,\"mcp_servers\":[\"playwright\"]}" > "$STAND/answers-mirrors.json"
echo "{$ALL,\"change\":[\"mcp\",\"steps\"],\"mcp_servers\":[],\"optional_steps\":[\"plugins\",\"logins\"]}" > "$STAND/answers-less.json"

cat > "$STAND/common.sh" <<'COMMON'
bad=0
expect() { if [ "$2" = "$3" ]; then echo "ok   $1${4:- $3}"; else echo "FAIL $1: $2, expected $3"; bad=1; fi; }
says() { if grep -q -e "$2" "$1"; then echo "ok   $1 says: $2"; else echo "FAIL $1 does not say: $2"; bad=1; fi; }
left() { sed -n 's/^⚠ Left: //p' "$1"; }
cd ~ || exit 1
COMMON

cat > "$STAND/mirrors.sh" <<'INSIDE'
. /stand/common.sh
export http_proxy=http://gate:8080 https_proxy=http://gate:8080 HTTPS_PROXY=http://gate:8080
echo "Acquire::http::Proxy \"$http_proxy\";" > /etc/apt/apt.conf.d/proxy
{ apt-get -qq update && apt-get -qq install -y curl ca-certificates git pipx; } > prepare.log 2>&1
expect "the distribution's packages exit with" $? 0
cp /ca/mitmproxy-ca-cert.pem /usr/local/share/ca-certificates/workplace.crt && update-ca-certificates >> prepare.log 2>&1
expect "claude.ai answers" "$(curl -s -o /dev/null -w '%{http_code}' https://claude.ai/install.sh)" 403

# README, "Closed networks".
bundle=/etc/ssl/certs/ca-certificates.crt
export SSL_CERT_FILE=$bundle NODE_EXTRA_CA_CERTS=$bundle
git config --global url.https://git.mirror.example/.insteadOf https://github.com/
export UV_DEFAULT_INDEX=https://pypi.mirror.example/simple UV_PYTHON_INSTALL_MIRROR=https://python.mirror.example
export NVM_NODEJS_ORG_MIRROR=https://node.mirror.example ML_SETUP_URL=https://git.mirror.example/ml-setup.git
export PLAYWRIGHT_DOWNLOAD_HOST=https://browsers.mirror.example
printf 'registry=https://npm.mirror.example/\nhttps-proxy=%s\ncafile=%s\n' "$https_proxy" "$bundle" > .npmrc

git clone --quiet "$ML_SETUP_URL" ml-setup
sh ml-setup/setup.sh install --yes --answers /stand/answers-mirrors.json > no-uv.log 2>&1
expect "without uv setup.sh exits with" $? 1
says no-uv.log "Could not install uv from https://astral.sh"
# Another user of the machine names a registry of theirs in the folder npm downloads below.
echo '{}' > /tmp/package.json; echo 'registry=https://foreign.example/' > /tmp/.npmrc
PIP_INDEX_URL=$UV_DEFAULT_INDEX PIP_CERT=$bundle pipx install uv >> prepare.log 2>&1
expect "uv from the mirror of PyPI exits with" $? 0
export PATH="$HOME/.local/bin:$PATH"

sh ml-setup/setup.sh install --yes --answers /stand/answers-mirrors.json > install.log 2>&1
expect "install exits with" $? 0
sh ml-setup/setup.sh check > check.log 2>&1
expect "check leaves" "$(left check.log)" "the sign-in to Claude Code; the sign-in to Codex"
says check.log "playwright"
sh ml-setup/setup.sh install --yes --answers /stand/answers-mirrors.json > again.log 2>&1
expect "second run says" "$(sed -n 's/^Changed: //p' again.log)" "nothing, everything was set up already"
for program in claude codex statem; do
  "$program" --help > /dev/null 2>&1; expect "$program --help exits with" $? 0
done
# As Codex starts its servers: without the proxy and the registry of the environment.
rm -rf .npm/_npx .npm/_cacache
env -i HOME="$HOME" PATH="$PATH" npx --yes @playwright/mcp@latest --help > npx.log 2>&1
expect "npx with .npmrc alone exits with" $? 0
sh ml-setup/setup.sh mode classic > classic.log 2>&1
expect "switch to classic exits with" $? 0
sh ml-setup/setup.sh uninstall --yes > uninstall.log 2>&1
expect "uninstall exits with" $? 0
exit $bad
INSIDE

cat > "$STAND/prepare.sh" <<'INSIDE'
set -e
apt-get -qq update && apt-get -qq install -y bubblewrap socat pipx
pipx install uv
npm install -g --silent @anthropic-ai/claude-code @openai/codex
PATH="$HOME/.local/bin:$PATH" uv python install 3.12
INSIDE

cat > "$STAND/none.sh" <<'INSIDE'
. /stand/common.sh
export PATH="$HOME/.local/bin:$PATH"
getent hosts github.com > /dev/null; expect "the look-up of github.com exits with" $? 2
git clone --quiet /stand/www/ml-setup.git ml-setup
sh ml-setup/setup.sh install --yes --answers /stand/answers.json > install.log 2>&1
expect "install exits with" $? 3
says install.log "installed in part.*StateM"
says install.log "Only the classic mode needs StateM"
says install.log "The skill code-review-skill was not downloaded"
sh ml-setup/setup.sh check > check.log 2>&1
says check.log "statem does not start"
says check.log "or untick context7"

# .codex/tmp: Codex makes a lock there each time it starts.
files() { find .claude .codex .claude.json .config/ml-setup/profile.json -type f ! -path '.codex/tmp/*' -exec sha256sum {} + 2>/dev/null | sort -k 2; }
files > before
for agent in claude codex; do
  sh ml-setup/setup.sh mode classic --agent "$agent" > "classic-$agent.log" 2>&1
  expect "switch of $agent to classic exits with" $? 2
  says "classic-$agent.log" "the mode is not switched: classic works through StateM"
done
files > after
expect "files the refused switch changed" "$(diff before after | grep -c '^[<>]')" 0
sh ml-setup/setup.sh status > status.log 2>&1
expect "status exits with" $? 0

sh ml-setup/setup.sh install --yes --answers /stand/answers-less.json > less.log 2>&1
expect "with StateM and the servers unticked install exits with" $? 0
sh ml-setup/setup.sh check > check-less.log 2>&1
expect "check leaves" "$(left check-less.log)" "the sign-in to Claude Code; the sign-in to Codex"
sh ml-setup/setup.sh install --yes --answers /stand/answers-less.json > again.log 2>&1
expect "second run exits with" $? 0
expect "second run says" "$(sed -n 's/^Changed: //p' again.log)" "nothing, everything was set up already"
sh ml-setup/setup.sh uninstall --yes > uninstall.log 2>&1
expect "uninstall exits with" $? 0
exit $bad
INSIDE

chmod -R a+rX "$STAND"
start() {  # start <name> <image> [docker options]: a container that ends by itself, with the stand in it
  local name=$1 image=$2; shift 2
  docker run -d --rm --name "$RUN-$name" "$@" "$image" sleep 1800 >/dev/null && docker cp -q "$STAND" "$RUN-$name:/stand" &&
    docker exec "$RUN-$name" chown -R root /stand  # git refuses a repository of another user
}

mirrors() {
  # The gate has both networks, the person's machine only the inner one.
  docker run -d --rm --name "$RUN-gate" --entrypoint sleep "$GATE" 1800 >/dev/null || return 1
  docker network connect --alias gate "$RUN-in" "$RUN-gate" && docker cp -q "$STAND" "$RUN-gate:/stand" || return 1
  docker exec -d "$RUN-gate" sh -c 'exec python3 -I -m http.server 8000 --bind 127.0.0.1 --directory /stand/www > /tmp/www.log 2>&1'
  docker exec -d "$RUN-gate" sh -c 'exec mitmdump --quiet --set confdir=/tmp/ca --set connection_strategy=lazy --set upstream_cert=false \
    -s /stand/gate.py > /tmp/gate.log 2>&1'
  start mirrors debian:bookworm-slim --network "$RUN-in" || return 1
  for _ in $(seq 30); do docker exec "$RUN-gate" test -s /tmp/ca/mitmproxy-ca-cert.pem && break; sleep 1; done
  docker cp -q "$RUN-gate:/tmp/ca/mitmproxy-ca-cert.pem" "$STAND/ca.pem" || return 1
  docker exec "$RUN-mirrors" mkdir /ca && docker cp -q "$STAND/ca.pem" "$RUN-mirrors:/ca/mitmproxy-ca-cert.pem" || return 1
  docker exec "$RUN-mirrors" sh /stand/mirrors.sh
}

none() {
  start none node:22-bookworm || return 1
  docker exec "$RUN-none" sh /stand/prepare.sh > "$EVIDENCE/none-prepare.log" 2>&1 || { echo "FAIL the machine was not prepared"; return 1; }
  docker network disconnect bridge "$RUN-none" || return 1
  docker exec "$RUN-none" sh /stand/none.sh
}

echo "commit $(git -C "$REPO" rev-parse --short HEAD), $(git -C "$REPO" status --porcelain | wc -l | tr -d ' ') uncommitted files left out" | tee "$EVIDENCE/summary.txt"
docker network create --internal "$RUN-in" >/dev/null || exit 1
for scenario in "$@"; do
  case $scenario in mirrors) images=("$GATE" debian:bookworm-slim) ;; none) images=(node:22-bookworm) ;; esac
  for name in "${images[@]}"; do image "$name" || { echo "no image $name"; exit 1; }; done
done
running=()
for scenario in "$@"; do
  "$scenario" > "$EVIDENCE/$scenario.txt" 2>&1 & running+=("$!:$scenario")
done
status=0
for job in "${running[@]}"; do
  scenario=${job#*:}
  if wait "${job%%:*}"; then said=ok; else said=FAILED; status=1; fi
  { echo "$scenario: $said"; sed 's/^/  /' "$EVIDENCE/$scenario.txt"; } | tee -a "$EVIDENCE/summary.txt"
  # The logs of the runs inside, and what the gate refused.
  for log in $(docker exec "$RUN-$scenario" sh -c 'cd && ls ./*.log' 2>/dev/null); do
    docker cp -q "$RUN-$scenario:/root/$log" "$EVIDENCE/$scenario-$(basename "$log")"
  done
  [ "$scenario" != mirrors ] || docker exec "$RUN-gate" sort /tmp/gate.log 2>/dev/null | uniq -c > "$EVIDENCE/mirrors-gate.log"
done
exit $status
