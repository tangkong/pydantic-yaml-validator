#!/usr/bin/env bash
# Runs the Neovim plugin tests with Neovim's config/state/data in a temporary
# directory, so a developer's own setup and trust store are never touched.
#   test/nvim/run.sh [python-with-pydantic-and-pyyaml]
set -euo pipefail
cd "$(dirname "$0")/../.."

python="${1:-python3}"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/pydantic-yaml-nvim-test.XXXXXX")"
trap 'rm -rf "$tmp"' EXIT
export XDG_CONFIG_HOME="$tmp/config" XDG_STATE_HOME="$tmp/state" XDG_DATA_HOME="$tmp/data" XDG_CACHE_HOME="$tmp/cache"

nvim --headless --clean -l test/nvim/test_util.lua
nvim --headless --clean -l test/nvim/test_plugin.lua "$python"
