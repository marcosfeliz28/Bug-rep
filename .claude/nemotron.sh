#!/usr/bin/env bash
# Nemotron en la nube: .claude/nemotron.sh "prompt" [archivo]
# La clave no va aquí: la añade el entorno (Network secrets, integrate.api.nvidia.com).
set -u
[ $# -ge 1 ] || { echo 'Uso: nemotron.sh "prompt" [archivo]' >&2; exit 2; }
body=$(mktemp); out=$(mktemp); trap 'rm -f "$body" "$out"' EXIT
for m in nvidia/nemotron-3-ultra-550b-a55b nvidia/nemotron-3.5-super-vl-120b-a12b; do
  jq -n --arg m "$m" --arg p "$1" --rawfile f "${2:-/dev/null}" \
    '{model:$m,max_tokens:16000,messages:[{role:"user",content:($p+(if $f=="" then "" else "\n\n"+$f end))}]}' >"$body" || exit 1
  code=$(curl -sS -m 280 -o "$out" -w '%{http_code}' -H 'Content-Type: application/json' \
    --data-binary @"$body" https://integrate.api.nvidia.com/v1/chat/completions)
  if [ "$code" = 200 ] && jq -er '.choices[0].message.content | select(. != null and . != "")' "$out"; then
    echo "[$m]" >&2; exit 0
  fi
  echo "[$m] fallo HTTP $code: $(head -c 300 "$out")" >&2
  case $code in 401|403) echo "Falta la clave de NVIDIA en el entorno o ya no vale." >&2; exit 1;; esac
done
exit 1
