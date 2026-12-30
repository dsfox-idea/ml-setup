#!/bin/bash
# From nothing to ready: the README command in throwaway containers of six Linux families, with the committed code.
#
#   .claude/skills/verify-ml-setup/scripts/clean.sh [family...]     # ubuntu fedora almalinux opensuse alpine debian
#
# In each: install, `check` (only the sign-ins may be left, and playwright where the system lacks the browser's libraries), a
# second run that changes nothing, `check` in classic, where the hooks run, uninstall, and the shell profiles as they were. Debian runs as a user without sudo, the others as root. Two containers at a time.
# Needs Docker whose containers reach this machine's 127.0.0.1 as host.docker.internal (Docker Desktop, colima).
# Evidence goes to /tmp/verify-ml-setup/<time>-clean/ and stays. The containers, the images this run downloaded and the
# server are removed at the end; images that were there before stay.
set -u
REPO=$(cd "$(dirname "$0")/../../../.." && pwd)
EVIDENCE=/tmp/verify-ml-setup/$(date +%Y%m%d-%H%M%S)-clean
RUN=mlclean$$
[ $# -gt 0 ] || set -- ubuntu fedora almalinux opensuse alpine debian

image_of() {
  case $1 in
    ubuntu) echo ubuntu:24.04 ;; fedora) echo fedora:43 ;; almalinux) echo almalinux:9 ;; opensuse) echo opensuse/leap:16.0 ;;
    alpine) echo alpine:3.23 ;; debian) echo debian:bookworm-slim ;; *) return 1 ;;
  esac
}
for family in "$@"; do image_of "$family" >/dev/null || { echo "unknown family $family" >&2; exit 2; }; done
docker info >/dev/null 2>&1 || { echo "Docker does not answer" >&2; exit 2; }
mkdir -p "$EVIDENCE"
STAND=$(mktemp -d /tmp/ml-setup-stand.XXXXXX)
downloaded=()
server=

cleanup() {
  # Only what this run created.
  docker ps -aq --filter "name=^$RUN-" | while read -r container; do docker rm -f "$container" >/dev/null; done
  for image in ${downloaded[@]+"${downloaded[@]}"}; do docker image rm "$image" >/dev/null 2>&1; done
  [ -z "$server" ] || kill "$server"
  rm -rf "$STAND"
  echo "cleanup: containers $RUN-*, downloaded images (${downloaded[*]-none}) and the server removed; evidence in $EVIDENCE"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# What GitHub gives the README command: setup.sh, the repository, the archive of the newest release (here: HEAD).
# Fetched, not cloned: only what HEAD reaches is served, in one pack.
commit=$(git -C "$REPO" rev-parse HEAD)
git init --quiet --bare "$STAND/ml-setup.git" || exit 1
(cd "$STAND/ml-setup.git" && git fetch --quiet --no-tags "$REPO" HEAD:refs/heads/main &&
  git symbolic-ref HEAD refs/heads/main && git tag v99.0.0 "$commit" && git repack -adq && git update-server-info &&
  mkdir -p "$STAND/ml-setup/archive/refs/tags" &&
  git archive --prefix=ml-setup-99.0.0/ -o "$STAND/ml-setup/archive/refs/tags/v99.0.0.tar.gz" "$commit" &&
  git show "$commit:setup.sh" > "$STAND/setup.sh") || exit 1
port=$(python3 -I -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
python3 -I -m http.server "$port" --bind 127.0.0.1 --directory "$STAND" >"$EVIDENCE/server.log" 2>&1 &
server=$!

echo '{"language":"en","agents":["claude","codex"],"name":"Ann","personal_email":"a@example.org","github":"login"}' > "$STAND/answers.json"
cat > "$STAND/inside.sh" <<'INSIDE'
# inside.sh <address> <what `check` may leave> <exit code of an install>: one person on a new machine
export ML_SETUP_URL=$1/ml-setup.git
cd ~ || exit 1
bad=0
expect() { if [ "$2" = "$3" ]; then echo "ok   $1${4:- $3}"; else echo "FAIL $1: $2, expected $3"; bad=1; fi; }
left() { sed -n 's/^⚠ Left: //p' "$1" | sed 's/has no library [^ ]*$/has no library/'; }
profiles() {  # without the empty line and the PATH line of uv's own installer: uv stays after an uninstall
  for file in .profile .bashrc .bash_profile .bash_login .zshrc .config/fish/conf.d/ml-setup.fish; do
    [ -f "$file" ] && grep -v -e '^$' -e '^\. "$HOME/.local/bin/env"$' "$file" | sed "s|^|$file: |"
  done
}
before=$(profiles)
if command -v curl >/dev/null; then get='curl -LsSf'; else get='wget -qO-'; fi
$get "$1/setup.sh" | sh -s -- install --yes --answers /answers.json > install.log 2>&1
expect "install exits with" $? "$3"
sh ml-setup/setup.sh check > check.log 2>&1
expect "check exits with" $? 1
expect "check leaves" "$(left check.log)" "$2"
sh ml-setup/setup.sh install --yes --answers /answers.json > again.log 2>&1
expect "second run exits with" $? "$3"
expect "second run says" "$(sed -n 's/^Changed: //p' again.log)" "nothing, everything was set up already"
# A new install is native, which has no hooks of the core: classic has them all.
sh ml-setup/setup.sh mode classic > classic.log 2>&1 && sh ml-setup/setup.sh mode classic --agent codex >> classic.log 2>&1
expect "switch to classic exits with" $? 0
sh ml-setup/setup.sh check > check-classic.log 2>&1
expect "check in classic leaves" "$(left check-classic.log)" "$2"
started=$(sed -n 's/.* in place, \([0-9]*\) started.*/\1/p' check-classic.log)
expect "hooks started in classic" "$([ "${started:-0}" -gt 5 ] && echo many || echo "$started")" many
# A command as the installed rules give it to the agent: a new machine may have no python3.
rule=$(sed -n 's|.*`\([^`]*/\.claude/hooks/env_keys\.py\) <.*|\1|p' .claude/CLAUDE.md | head -n 1)
echo 'KEY=1' > sample.env
expect "a command of the rules (python3: $(command -v python3 || echo none)) says" "$(sh -c "$rule sample.env" 2>&1)" KEY
sh ml-setup/setup.sh uninstall --yes > uninstall.log 2>&1
expect "uninstall exits with" $? 0
expect "profiles after it" "$(profiles)" "$before" " are what they were"
exit $bad
INSIDE

drive() {  # drive <family>: the logs of one container, its result as the last line of <family>.txt
  local family=$1 name=$RUN-$1 who=root home=/root code=0
  local left="the sign-in to Claude Code; the sign-in to Codex; the sign-in to GitHub CLI"
  # Playwright knows the libraries of Debian and Ubuntu only, and puts them in with administrator rights.
  local browser="; MCP playwright: the browser does not start, the system has no library"
  [ "$family" = ubuntu ] || left+=$browser
  # The container ends by itself: nothing here can wait longer.
  docker run -d --rm --name "$name" --add-host host.docker.internal:host-gateway "$(image_of "$family")" sleep 2400 >/dev/null || return 1
  docker cp -q "$STAND/inside.sh" "$name:/inside.sh" && docker cp -q "$STAND/answers.json" "$name:/answers.json" || return 1
  if [ "$family" = ubuntu ]; then  # its image has neither curl nor wget
    docker exec "$name" sh -c 'apt-get -qq update && apt-get -qq install -y curl ca-certificates' >"$EVIDENCE/$family-prepare.log" 2>&1 || return 1
  fi
  if [ "$family" = debian ]; then
    who=ann home=/home/ann left="no gh; the sign-in to Claude Code; the sign-in to Codex$browser" code=3  # installed in part
    docker exec "$name" sh -c 'apt-get -qq update && apt-get -qq install -y curl ca-certificates && useradd -m -s /bin/bash ann' \
      >"$EVIDENCE/$family-prepare.log" 2>&1 || return 1
    # Without git and without rights the setup stops with the command for an administrator, who then runs it.
    docker exec -u "$who" -e "HOME=$home" "$name" sh -c 'cd &&
      curl -LsSf "$1/setup.sh" | ML_SETUP_URL=$1/ml-setup.git sh -s -- install --yes --answers /answers.json' \
      sh "http://host.docker.internal:$port" > "$EVIDENCE/$family-first.log" 2>&1
    if [ $? = 2 ] && grep -q 'Ask the administrator to run: .*apt-get install -y git' "$EVIDENCE/$family-first.log"; then
      echo "ok   without git the setup names the command for an administrator" > "$EVIDENCE/$family.txt"
    else
      echo "FAIL without git the setup names no command for an administrator" > "$EVIDENCE/$family.txt"
      return 1
    fi
    docker exec "$name" apt-get -qq install -y git >> "$EVIDENCE/$family-prepare.log" 2>&1 || return 1
  fi
  docker exec -u "$who" -e "HOME=$home" "$name" sh /inside.sh "http://host.docker.internal:$port" "$left" "$code" >> "$EVIDENCE/$family.txt" 2>&1
  code=$?
  for log in install check again classic check-classic uninstall; do docker cp -q "$name:$home/$log.log" "$EVIDENCE/$family-$log.log" 2>/dev/null; done
  docker rm -f "$name" >/dev/null
  return $code
}

echo "commit $(git -C "$REPO" rev-parse --short HEAD), $(git -C "$REPO" status --porcelain | wc -l | tr -d ' ') uncommitted files left out" | tee "$EVIDENCE/summary.txt"
status=0
while [ $# -gt 0 ]; do
  pair=("${@:1:2}"); shift ${#pair[@]}
  jobs_of=()
  for family in "${pair[@]}"; do
    image=$(image_of "$family")
    if ! docker image inspect "$image" >/dev/null 2>&1; then
      downloaded+=("$image")  # before the download: one that is interrupted may still leave the image
      docker pull --quiet "$image" >/dev/null || { echo "$family: no image" | tee -a "$EVIDENCE/summary.txt"; status=1; continue; }
    fi
    drive "$family" & jobs_of+=("$!:$family")
  done
  for job in ${jobs_of[@]+"${jobs_of[@]}"}; do
    if wait "${job%%:*}"; then said=ok; else said=FAILED; status=1; fi
    { echo "${job#*:}: $said"; sed 's/^/  /' "$EVIDENCE/${job#*:}.txt" 2>/dev/null; } | tee -a "$EVIDENCE/summary.txt"
  done
done
exit $status
