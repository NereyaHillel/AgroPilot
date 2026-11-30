#!/usr/bin/env bash
# Run a command and pass only if it exits with exactly the expected code.
# Usage: expect_exit.sh CODE COMMAND [ARGS...]
want="$1"
shift
"$@"
got=$?
if [ "$got" -ne "$want" ]; then
  echo "expected exit $want, got $got: $*" >&2
  exit 1
fi
echo "exit $got as expected: $*"
