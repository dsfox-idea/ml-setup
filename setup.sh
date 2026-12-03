#!/usr/bin/env sh
# macOS and Linux: installs uv when it is missing, updates this checkout, runs the wizard on Python 3.12.
#   Run on its own (curl -LsSf .../setup.sh | sh), it first clones the repository into ~/ml-setup.
set -eu
repo=$(cd "$(dirname "$0")" && pwd)

if [ ! -d "$repo/ml_setup" ]; then
  target=${ML_SETUP_HOME:-$HOME/ml-setup}
  if [ ! -d "$target/ml_setup" ]; then
    if ! git --version >/dev/null 2>&1; then
      echo "The setup needs git. Install it (macOS: xcode-select --install) and run this command again." >&2
      exit 1
    fi
    echo "Downloading the setup into $target..."
    git clone --quiet "${ML_SETUP_URL:-https://github.com/dsfox-idea/ml-setup.git}" "$target"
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

if [ -d "$repo/.git" ] && command -v git >/dev/null 2>&1 && git -C "$repo" rev-parse --abbrev-ref '@{upstream}' >/dev/null 2>&1; then
  git -C "$repo" pull --ff-only --quiet || echo "Could not update the setup repository; continuing with the local copy."
fi

cd "$repo"
exec uv run --no-project --python 3.12 python -m ml_setup "$@"
