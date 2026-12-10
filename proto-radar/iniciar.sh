#!/bin/sh
# Lanzador para Linux y macOS.
cd "$(dirname "$0")" || exit 1
command -v python3 >/dev/null 2>&1 || { echo "No se encontró python3 (se requiere 3.10 o superior)."; exit 1; }
exec python3 radar.py --open "$@"
