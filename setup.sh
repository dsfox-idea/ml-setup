#!/usr/bin/env sh
# macOS and Linux: installs uv when it is missing, updates this checkout, runs the wizard on Python 3.12.
#   Run on its own (curl -LsSf .../setup.sh | sh), it first clones the repository into ~/ml-setup.
#   That clone follows the stable channel: the newest release tag vX.Y.Z, the version that passed the Windows suites
#   (git -C ~/ml-setup config ml-setup.channel main follows main instead). Any other copy pulls its branch.
set -eu
repo=$(cd "$(dirname "$0")" && pwd)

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
    if ! git --version >/dev/null 2>&1; then
      echo "The setup needs git. Install it (macOS: xcode-select --install) and run this command again." >&2
      exit 1
    fi
    echo "Downloading the setup into $target..."
    git clone --quiet "${ML_SETUP_URL:-https://github.com/dsfox-idea/ml-setup.git}" "$target"
    git -C "$target" config ml-setup.channel stable
    release=$(newest_release "$target")
    [ -z "$release" ] || git -C "$target" checkout --quiet --detach "$release"
  elif [ -d "$target/.git" ] && git --version >/dev/null 2>&1; then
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
    curl -LsSf https://astral.sh/uv/install.sh | sh
  fi
  PATH="$HOME/.local/bin:$PATH"
  export PATH
fi

if [ -d "$repo/.git" ] && command -v git >/dev/null 2>&1; then
  update_checkout "$repo"
fi

cd "$repo"
exec uv run --no-project --python 3.12 python -m ml_setup "$@"
