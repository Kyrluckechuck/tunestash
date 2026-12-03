#!/usr/bin/env sh
# POSIX-compatible: avoid bash-specific options for portability
set -eu

# Point git at the tracked .githooks directory. Copying hooks into .git/hooks
# left stale copies running after the tracked hook changed.
ROOT_DIR=$(git rev-parse --show-toplevel)
HOOKS_SRC="$ROOT_DIR/.githooks"

if [ ! -d "$HOOKS_SRC" ]; then
  echo "❌ Hooks source directory not found: $HOOKS_SRC"
  exit 1
fi

chmod +x "$HOOKS_SRC"/*
git config core.hooksPath .githooks
rm -f "$ROOT_DIR/.git/hooks/pre-commit"

echo "✅ Git hooks installed (core.hooksPath=.githooks)."
