#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
case "${1:-native}" in
  native) dir=build-native; mock=OFF ;;
  mock) dir=build-mock; mock=ON ;;
  *) echo 'Usage: ./build.sh [native|mock]' >&2; exit 2 ;;
esac
cmake -S . -B "$dir" -DCMAKE_BUILD_TYPE=Release -DLAB_MOCK="$mock" -DSONY_SDK_ROOT="${SONY_SDK_ROOT:-$HOME/dev/sony-sdk/SimpleCli}" -DBUILD_TESTING=ON
cmake --build "$dir" --parallel "${JOBS:-1}"
ctest --test-dir "$dir" --output-on-failure
