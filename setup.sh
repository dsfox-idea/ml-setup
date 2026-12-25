#!/usr/bin/env sh
# macOS and Linux: installs uv when it is missing, updates this checkout, runs the wizard on Python 3.12.
#   Run on its own (curl -LsSf .../setup.sh | sh), it first clones the repository into ~/ml-setup. Without git it
#   downloads the archive of the newest release instead: the wizard installs git and turns the copy into a clone.
#   That clone follows the stable channel: the newest release tag vX.Y.Z, the version that passed the Windows suites
#   (git -C ~/ml-setup config ml-setup.channel main follows main instead). Any other copy pulls its branch.
set -eu
repo=$(cd "$(dirname "$0")" && pwd)

fetch() {  # fetch <url>: to standard output, with what a clean machine has
  if command -v curl >/dev/null 2>&1; then curl -LsSf "$1"; else wget -qO- "$1"; fi
}

has_git() {
  # macOS without the command line tools has a /usr/bin/git that only opens a window offering to install them.
  if [ "$(uname -s)" = Darwin ] && [ "$(command -v git)" = /usr/bin/git ]; then
    xcode-select -p >/dev/null 2>&1 || return 1
  fi
  git --version >/dev/null 2>&1
}

download_release() {  # download_release <url> <target>: the newest release without git; .ml-setup-archive says which
  # The list of tags git itself reads (no API, no limit of requests); its first line holds a NUL.
  release=$(fetch "$1/info/refs?service=git-upload-pack" | LC_ALL=C tr -d '\000' \
    | LC_ALL=C sed -n 's#^.*refs/tags/\(v[0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\)$#\1#p' \
    | sort -t . -k 1.2,1n -k 2,2n -k 3,3n | tail -n 1)
  if [ -z "$release" ]; then
    echo "Could not read the releases of $1. Check the network, or install git, and run this command again." >&2
    exit 1
  fi
  rmdir "$2" 2>/dev/null || true  # git clone takes an empty folder too
  if [ -e "$2" ]; then
    echo "$2 exists and is not the setup: move it away and run this command again." >&2
    exit 1
  fi
  mkdir -p "$(dirname "$2")"
  partial=$(mktemp -d "$2.XXXXXX")
  # Into a file first: in a pipe a failed download is an empty archive, which tar of macOS takes for a good one.
  if ! { fetch "${1%.git}/archive/refs/tags/$release.tar.gz" > "$partial/.archive" \
      && tar -xzf "$partial/.archive" -C "$partial" --strip-components 1 && rm "$partial/.archive"; }; then
    rm -rf "$partial"
    echo "Could not download $release of the setup. Run this command again." >&2
    exit 1
  fi
  printf '%s\n%s\n' "$1" "$release" > "$partial/.ml-setup-archive"
  chmod 755 "$partial"
  mv "$partial" "$2"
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
  elif [ -d "$target/.git" ] && has_git; then
    # Before its own script runs: an older copy's script may not know the channel yet.
    update_checkout "$(cd "$target" && pwd)"
  fi
  # Piped into sh, standard input is this script: the wizard reads its answers from the terminal instead.
  if [ ! -t 0 ] && (: </dev/tty) 2>/dev/null; then
    exec sh "$target/setup.sh" "$@" </dev/tty
  fi
  exec sh "$target/setup.sh" "$@"
fi

if ! command -v uv >/dev/null 2>&1; then
  if [ ! -x "$HOME/.local/bin/uv" ]; then
    echo "Installing uv (Python manager for the wizard)..."
    fetch https://astral.sh/uv/install.sh | sh
  fi
  PATH="$HOME/.local/bin:$PATH"
  export PATH
fi

if [ -d "$repo/.git" ] && has_git; then
  update_checkout "$repo"
fi

cd "$repo"
exec uv run --no-project --python 3.12 python -m ml_setup "$@"
