#!/usr/bin/env bash
# Kept for muscle memory. This script used to auto-increment the patch
# version on every run; that is now opt-in via BUMP=patch|minor|major.
# See publish_payments.sh for usage.
exec "$(dirname "$0")/publish_payments.sh" "$@"
