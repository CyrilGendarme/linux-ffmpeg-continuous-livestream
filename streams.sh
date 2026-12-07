#!/bin/bash
# Manage the streams and their destinations (RTMP URLs, stream keys).
# Without arguments: interactive menu. ./streams.sh --help for the commands.
DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
cd "$DIR" || exit 1
exec python3 -m livestream.manage "$@"
