#!/usr/bin/env sh
# macOS and Linux: installs uv when it is missing, updates this checkout, runs the wizard on Python 3.12.
#   Run on its own (curl -LsSf .../setup.sh | sh), it first clones the repository into ~/ml-setup. Without git it
#   downloads the archive of the newest release instead; the wizard installs git, and the copy becomes a clone.
#   That clone follows the stable channel: the newest release tag vX.Y.Z, the version that passed the Windows suites
#   (git -C ~/ml-setup config ml-setup.channel main follows main instead). Any other copy pulls its branch.
set -eu
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE  # set when a git hook starts this: git would work on that repository
repo=$(cd "$(dirname "$0")" && pwd)

fetch() {  # fetch <url>: to standard output, with what a clean machine has
  if command -v curl >/dev/null 2>&1; then
    curl -LsSf --connect-timeout 30 --max-time 600 "$1"
  else
    wget -q -T 30 -O - "$1"
  fi
}

has_git() {
  # macOS without the command line tools has a /usr/bin/git that only opens a window offering to install them.
  if [ "$(uname -s)" = Darwin ] && [ "$(command -v git)" = /usr/bin/git ]; then
    xcode-select -p >/dev/null 2>&1 || return 1
  fi
  git --version >/dev/null 2>&1
}

download_release() {  # download_release <url> <target>: the newest release without git; .ml-setup-archive says which
  rmdir "$2" 2>/dev/null || true  # git clone takes an empty folder too
  if [ -e "$2" ]; then
    echo "$2 exists and is not the setup: move it away and run this command again." >&2
    exit 1
  fi
  mkdir -p "$(dirname "$2")"
  partial=$(mktemp -d "$2.XXXXXX")
  # Into files, not pipes: a pipe hides a download cut short, and its beginning looks like an older release.
  # The list of tags is the one git itself reads (no API, no limit of requests); its first line holds a NUL.
  if fetch "$1/info/refs?service=git-upload-pack" > "$partial/refs"; then
    release=$(LC_ALL=C tr -d '\000' < "$partial/refs" \
      | LC_ALL=C sed -n 's#^.*refs/tags/\(v[0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\)$#\1#p' \
      | sort -t . -k 1.2,1n -k 2,2n -k 3,3n | tail -n 1)
  else
    release=
  fi
  if ! { [ -n "$release" ] && mkdir "$partial/copy" \
      && fetch "${1%.git}/archive/refs/tags/$release.tar.gz" > "$partial/archive" \
      && tar -xzf "$partial/archive" -C "$partial/copy" --strip-components 1 \
      && printf '%s\n%s\n' "$1" "$release" > "$partial/copy/.ml-setup-archive" && mv "$partial/copy" "$2"; }; then
    rm -rf "$partial"
    echo "Could not download ${release:-a release of} the setup. Check the network, or install git, and run this command again." >&2
    exit 1
  fi
  rm -rf "$partial"
}

adopt_archive() {  # adopt_archive <copy>: once there is git, the unpacked archive becomes a clone at its release
  if [ ! -f "$1/.ml-setup-archive" ] || ! has_git; then return 0; fi
  if [ ! -d "$1/.git" ]; then
    { read -r url; read -r release; } < "$1/.ml-setup-archive"
    # Made aside and moved in whole: a run cut short leaves the archive as it was. No file of the copy changes.
    rm -rf "$1/.git.part"
    if ! { git clone --quiet --no-checkout -- "$url" "$1/.git.part" \
        && git -C "$1/.git.part" config ml-setup.channel stable \
        && git -C "$1/.git.part" update-ref --no-deref HEAD "refs/tags/$release^{commit}" \
        && git -C "$1/.git.part" read-tree HEAD && mv "$1/.git.part/.git" "$1/.git"; }; then
      rm -rf "$1/.git.part"
      echo "Could not connect the setup copy to its repository, so it does not update yet; the next run tries again."
      return 0
    fi
    rmdir "$1/.git.part"
  fi
  rm -f "$1/.ml-setup-archive"
}

ensure_uv() {
  if command -v uv >/dev/null 2>&1; then return 0; fi
  if [ ! -x "$HOME/.local/bin/uv" ]; then
    echo "Installing uv (Python manager for the wizard)..."
    fetch https://astral.sh/uv/install.sh | sh || true  # a pipe hides a failed download: uv itself is looked for below
  fi
  PATH="$HOME/.local/bin:$PATH"
  export PATH
  if ! command -v uv >/dev/null 2>&1; then
    echo "Could not install uv from https://astral.sh. Check the network, or install uv yourself (pipx install uv, or your" >&2
    echo "package manager) and run this command again. More: \"Closed networks\" in README.md." >&2
    exit 1
  fi
}

newest_release() {  # newest_release <checkout>: the newest vX.Y.Z tag, empty without one
  git -C "$1" tag -l 'v[0-9]*' --sort=-v:refname | head -n 1
}

pull_branch() {  # pull_branch <checkout>
  if git -C "$1" rev-parse --abbrev-ref '@{upstream}' >/dev/null 2>&1; then
    git -C "$1" pull --ff-only --quiet || echo "Could not update the setup repository; continuing with the local copy."
  fi
}

update_checkout() {  # update_checkout <checkout>: to the newest release (stable), main's tip (main) or its branch
  checkout=$1
  channel=$(git -C "$checkout" config --get ml-setup.channel || true)
  # A copy the launcher made before the channel existed follows it from now on.
  if [ -z "$channel" ] && [ "$checkout" = "$(cd "${ML_SETUP_HOME:-$HOME/ml-setup}" 2>/dev/null && pwd)" ]; then
    channel=stable
    git -C "$checkout" config ml-setup.channel stable
  fi
  case "$channel" in
    stable)
      if ! git -C "$checkout" fetch --quiet --tags origin; then
        echo "Could not update the setup repository; continuing with the local copy."
        return 0
      fi
      release=$(newest_release "$checkout")
      if [ -z "$release" ]; then
        pull_branch "$checkout"
      elif [ -n "$(git -C "$checkout" status --porcelain)" ]; then
        # Off its branch, at the same commit: an older copy's own script pulls main whenever HEAD has an upstream.
        git -C "$checkout" checkout --quiet --detach || true
        echo "The setup copy has local changes; it stays at its version."
      # Forward only: a copy already past the newest release waits for the next one.
      elif git -C "$checkout" merge-base --is-ancestor HEAD "$release" \
          && [ "$(git -C "$checkout" rev-parse HEAD)" != "$(git -C "$checkout" rev-parse "$release^{commit}")" ]; then
        git -C "$checkout" checkout --quiet --detach "$release" \
          || echo "Could not move the setup to $release; continuing with the local copy."
      fi
      ;;
    main)
      if git -C "$checkout" symbolic-ref -q HEAD >/dev/null; then
        pull_branch "$checkout"
      # From a release (a detached HEAD) back onto the branch. It is as old as the clone, so it moves to origin's main
      # before the checkout: whatever fails, the release stays.
      elif ! { git -C "$checkout" fetch --quiet origin main:main && git -C "$checkout" checkout --quiet main \
          && git -C "$checkout" branch --quiet --set-upstream-to=origin/main; }; then
        echo "Could not move the setup to main; continuing with the local copy."
      fi
      ;;
    *) pull_branch "$checkout" ;;
  esac
}

if [ ! -d "$repo/ml_setup" ]; then
  target=${ML_SETUP_HOME:-$HOME/ml-setup}
  target=${target%/}
  if [ ! -d "$target/ml_setup" ]; then
    url=${ML_SETUP_URL:-https://github.com/dsfox-idea/ml-setup.git}
    echo "Downloading the setup into $target..."
    if has_git; then
      git clone --quiet "$url" "$target"
      git -C "$target" config ml-setup.channel stable
      release=$(newest_release "$target")
      [ -z "$release" ] || git -C "$target" checkout --quiet --detach "$release"
    else
      download_release "$url" "$target"
    fi
  elif adopt_archive "$target" && [ -d "$target/.git" ] && has_git; then
    # Before its own script runs: an older copy's script may not know the channel yet.
    update_checkout "$(cd "$target" && pwd)"
  fi
  # Piped into sh, standard input is this script: the wizard reads its answers from the terminal instead.
  if [ ! -t 0 ] && (: </dev/tty) 2>/dev/null; then
    exec </dev/tty
  fi
  [ -f "$target/.ml-setup-archive" ] || exec sh "$target/setup.sh" "$@"
  ensure_uv  # the release's own script may know curl only
  # Here and not in the wizard: the release in the archive may be older than archives themselves.
  code=0
  sh "$target/setup.sh" "$@" || code=$?
  adopt_archive "$target"
  exit "$code"
fi

ensure_uv
adopt_archive "$repo"
if [ -d "$repo/.git" ] && has_git; then
  update_checkout "$repo"
fi

cd "$repo"
exec uv run --no-project --python 3.12 python -m ml_setup "$@"
