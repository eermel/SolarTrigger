#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
case "${1:-native}" in
 native) cd build-native ;;
 mock) cd build-mock ;;
 *) echo 'Usage: ./run.sh [native|mock]' >&2; exit 2 ;;
esac
exec ./sony-remote-lab
