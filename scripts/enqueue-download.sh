#!/bin/sh
set -eu
umask 077

queue=$1
id=$(jq -ner '
  env.SLSKD_SCRIPT_DATA | fromjson | select(.type == "DownloadFileComplete")
  | .id | select(type == "string" and test("^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$"))
')
event_file=$(mktemp "$queue/../event.XXXXXXXX")
trap 'rm -f -- "$event_file"' EXIT
printf '%s\n' "$SLSKD_SCRIPT_DATA" > "$event_file"
# Preserve any in-progress rename recorded for a duplicate event.
mv -n -- "$event_file" "$queue/$id.json"
