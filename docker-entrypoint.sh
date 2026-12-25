#!/bin/sh
set -eu

data_dir="${DATA_DIR:-/data}"
output_dir="${OUTPUT_DIR:-/output}"
music_dir="${MUSIC_DIR:-/music}"

reset_settings=$(printf '%s' "${RESET_SAVED_SETTINGS:-}" | tr '[:upper:]' '[:lower:]')
saved_uid=""
saved_gid=""
case "$reset_settings" in
  1|true|yes|on) ;;
  *)
    if [ -f "$data_dir/settings.json" ]; then
      saved_ids=$(python -c 'import json,sys
try:
    with open(sys.argv[1]) as f:
        data = json.load(f)
except (OSError, ValueError):
    data = {}
for key in ("OUTPUT_UID", "OUTPUT_GID"):
    value = data.get(key, "")
    print(value if isinstance(value, str) and value.isdigit() else "")' "$data_dir/settings.json")
      saved_uid=$(printf '%s\n' "$saved_ids" | sed -n '1p')
      saved_gid=$(printf '%s\n' "$saved_ids" | sed -n '2p')
    fi
    ;;
esac
if [ -z "${OUTPUT_UID:-}" ] && [ -n "$saved_uid" ]; then
  OUTPUT_UID="$saved_uid"
  export OUTPUT_UID
fi
if [ -z "${OUTPUT_GID:-}" ] && [ -n "$saved_gid" ]; then
  OUTPUT_GID="$saved_gid"
  export OUTPUT_GID
fi
uid="${OUTPUT_UID:-${PUID:-10001}}"
if [ -n "${OUTPUT_GID:-}" ]; then
  gid="$OUTPUT_GID"
elif [ -n "${OUTPUT_UID:-}" ]; then
  gid="$OUTPUT_UID"
else
  gid="${PGID:-$uid}"
fi

for directory in "$data_dir" "$output_dir" "$music_dir"; do
  case "$directory" in
    ""|/)
      echo "DATA_DIR, OUTPUT_DIR and MUSIC_DIR must not be empty or the filesystem root." >&2
      exit 2
      ;;
  esac
done
case "$uid" in
  ""|*[!0-9]*)
    echo "PUID/PGID and OUTPUT_UID/OUTPUT_GID must be numeric." >&2
    exit 2
    ;;
esac
case "$gid" in
  ""|*[!0-9]*)
    echo "PUID/PGID and OUTPUT_UID/OUTPUT_GID must be numeric." >&2
    exit 2
    ;;
esac
if [ "$uid" -eq 0 ] || [ "$gid" -eq 0 ]; then
  echo "Hiero Memories must not use root UID/GID; choose nonzero PUID/PGID values." >&2
  exit 2
fi

mkdir -p -- "$data_dir" "$output_dir" "$music_dir" "$data_dir/previews" "$data_dir/work"
chown -- "$uid:$gid" "$data_dir" "$output_dir" "$music_dir" "$data_dir/previews" "$data_dir/work"
if [ -d "$data_dir/work" ]; then
  chown -R -- "$uid:$gid" "$data_dir/work"
fi
for name in settings.json history.json rejected.json job-status.json \
            settings.json.tmp history.json.tmp rejected.json.tmp job-status.json.tmp; do
  if [ -e "$data_dir/$name" ]; then
    chown -- "$uid:$gid" "$data_dir/$name"
  fi
done

exec gosu "$uid:$gid" python -u /app/memory.py "$@"
