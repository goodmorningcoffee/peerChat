#!/bin/sh
# Run every test. Standard library only; nothing leaves 127.0.0.1; your own ~/.peerchat is not touched.
#   ./run_tests.sh              all tests
#   ./run_tests.sh -k claim     only tests whose name contains "claim"
cd "$(dirname "$0")" || exit 1
exec "${PYTHON:-python3}" -m unittest discover -s tests -t . "$@"
