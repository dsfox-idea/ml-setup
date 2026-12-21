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
  channel=$(git -C "$repo" config --get ml-setup.channel || true)
  # A copy the launcher made before the channel existed follows it from now on.
  if [ -z "$channel" ] && [ "$repo" = "$(cd "${ML_SETUP_HOME:-$HOME/ml-setup}" 2>/dev/null && pwd)" ]; then
    channel=stable
    git -C "$repo" config ml-setup.channel stable
  fi
  release=""
  if [ "$channel" = stable ]; then
    if git -C "$repo" fetch --quiet --tags origin; then
      release=$(newest_release "$repo")
    else
      echo "Could not update the setup repository; continuing with the local copy."
    fi
  fi
  if [ -n "$release" ]; then
    # Forward only: a copy already past the newest release waits for the next one.
    if git -C "$repo" merge-base --is-ancestor HEAD "$release" && [ "$(git -C "$repo" rev-parse HEAD)" != "$(git -C "$repo" rev-parse "$release^{commit}")" ]; then
      git -C "$repo" checkout --quiet --detach "$release" || echo "Could not move the setup to $release; continuing with the local copy."
    fi
  elif [ "$channel" != stable ] || [ -z "$(newest_release "$repo")" ]; then
    if git -C "$repo" rev-parse --abbrev-ref '@{upstream}' >/dev/null 2>&1; then
      git -C "$repo" pull --ff-only --quiet || echo "Could not update the setup repository; continuing with the local copy."
    fi
  fi
fi

cd "$repo"
exec uv run --no-project --python 3.12 python -m ml_setup "$@"
