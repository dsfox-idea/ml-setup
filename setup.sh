#!/usr/bin/env sh
# macOS and Linux: installs uv when it is missing, updates this checkout, runs the wizard on Python 3.12.
set -eu
repo=$(cd "$(dirname "$0")" && pwd)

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
