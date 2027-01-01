#!/bin/sh
# Earlier versions ran as root, so their data belongs to root. Hand the files this app
# writes to its own user, by name, then continue without root. People keep other things
# in this folder too (a compose file, another container's data), and those stay as they are.
set -e

# Without write access the app cannot open its database, so say what to change instead.
stop_if_read_only() {
    for path in "$1" "$1/db.sqlite"; do
        if [ -e "$path" ] && [ ! -w "$path" ]; then
            owner="$(stat -c %u:%g "$path")"
            echo "Cannot start: $path belongs to user $owner, and this container may not write to it." >&2
            case "$owner" in
                0:*) echo "Start once without \"user:\" and \"cap_drop:\", so the app can take it over." >&2 ;;
                *) echo "Add this to the service in your compose file: user: \"$owner\"" >&2 ;;
            esac
            exit 1
        fi
    done
}

as_app() { setpriv --reuid=app --regid=app --init-groups --inh-caps=-all "$@"; }

# sh has no local variables, so nothing below may reuse "dir" or "pattern".
# own_files DIR NAME...: root's regular files with these names, directly in DIR. Links are not followed.
own_files() {
    dir=$1; shift
    for pattern; do
        find "$dir" -xdev -mindepth 1 -maxdepth 1 -type f -user 0 -name "$pattern" \
            -exec chown -h app:app {} + 2>/dev/null || true
    done
}
# own_folder DIR NAME...: a folder that holds only this app's files, if it is root's, and those files.
own_folder() {
    if [ -e "$1/PG_VERSION" ]; then return 0; fi
    find "$1" -xdev -maxdepth 0 -user 0 -exec chown -h app:app {} + 2>/dev/null || true
    own_files "$@"
}
# A test file is the only sure check: a read-only disk still looks writable to root.
can_write() {
    as_app sh -c 'f=$(mktemp "$1/.write-XXXXXX") && rm -f "$f"' sh "$1" 2>/dev/null
}
# unusable TEST DIR NAME...: the first of these files that the app's user may not read or write.
unusable() {
    wanted=$1; dir=$2; shift 2
    for pattern; do
        as_app find "$dir" -mindepth 1 -maxdepth 1 -type f -name "$pattern" ! "$wanted" -print 2>/dev/null || true
    done | head -n 1
}

if [ "$(id -u)" != 0 ]; then
    stop_if_read_only "${DATA_DIR:-/data}"
    exec "$@"
fi

# The data folder and the two folders in it may be links. No other link is followed.
data="$(readlink -m "${DATA_DIR:-/data}")"
mkdir -p "$data"
problem=
if ! as_app true 2>/dev/null; then
    # Asked before anything changes owner, because without these rights root needs to keep the files
    problem="this container may not change user"
else
    can_write "$data" || chown -h app:app "$data" 2>/dev/null || true
    can_write "$data" || problem="user 10001 may not write to $data"
    own_files "$data" db.sqlite db.sqlite-wal db.sqlite-shm db.sqlite-journal 'db.sqlite.before-v*' \
        venue_cache.json secret.key 'secret.key.*.tmp'
    file="$(unusable -readable "$data" db.sqlite db.sqlite-wal db.sqlite-shm venue_cache.json secret.key)"
    [ "$file" ] || file="$(unusable -writable "$data" db.sqlite db.sqlite-wal db.sqlite-shm venue_cache.json)"
    [ -z "$file" ] || problem="user 10001 may not use $file"

    for name in feeds uploads; do
        folder="$(readlink -m "$data/$name")"
        case "$folder/" in
            "$data"/*) mkdir -p "$folder" 2>/dev/null || true; mount=inside ;;
            /proc/* | /sys/* | /dev/* | /run/*) mount=/ ;;
            *) mount="$(stat -c %m "$folder" 2>/dev/null || echo /)" ;;
        esac
        # The app can write in its data folder. A link it made there must not hand it the system's own files.
        if [ "$mount" = / ]; then
            echo "$data/$name links to $folder, which is not a mounted folder, so its owner was left as it is." >&2
            continue
        fi
        own_folder "$folder" '*.ics' '*.xlsx' '*.csv' '*.pdf' '*.tmp'
        file="$(unusable -readable "$folder" '*.ics' '*.xlsx' '*.csv' '*.pdf')"
        [ -z "$file" ] || problem="user 10001 may not read $file"
        can_write "$folder" || problem="user 10001 may not write to $folder"
    done
fi

if [ "$problem" ]; then
    # Some network shares and locked-down containers do not allow this. Keep the app working.
    stop_if_read_only "$data"
    echo "WARNING: $problem, so the app keeps running as root. To change that, give user 10001 the app's own files and folders in $data." >&2
    exec "$@"
fi
exec setpriv --reuid=app --regid=app --init-groups --inh-caps=-all "$@"
