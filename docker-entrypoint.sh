#!/bin/sh
# Earlier versions ran as root, so their volumes belong to root. Hand the data
# to the app's own user, then continue without root.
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

if [ "$(id -u)" = 0 ]; then
    # The data folder and the two folders in it may be links. No other link is followed.
    data="$(readlink -m "${DATA_DIR:-/data}")"
    mkdir -p "$data"
    set -- "$data" -- "$@"
    for name in feeds uploads; do
        folder="$(readlink -m "$data/$name")"
        case "$folder/" in
            "$data"/*) mkdir -p "$folder" 2>/dev/null || true; continue ;;
            /proc/* | /sys/* | /dev/* | /run/*) mount=/ ;;
            *) mount="$(stat -c %m "$folder" 2>/dev/null || echo /)" ;;
        esac
        # The app can write in its data folder. A link it made there must not hand it the system's own files.
        if [ "$mount" = / ]; then
            echo "$data/$name links to $folder, which is not a mounted folder, so its owner was left as it is." >&2
        else
            set -- "$folder" "$@"
        fi
    done
    # From here on, "$@" is: the folders, then --, then the command.
    owner="$(id -u app)"
    ready=yes
    as_app true 2>/dev/null || ready=
    while [ "$1" != -- ]; do
        if [ "$ready" ]; then
            find "$1" ! -uid "$owner" -exec chown -h app:app {} + 2>/dev/null || true
            [ -z "$(as_app find "$1" \( ! -writable -o ! -readable \) ! -type l -print 2>&1 | head -n 1)" ] || ready=
        fi
        shift
    done
    shift
    if [ "$ready" ]; then
        exec setpriv --reuid=app --regid=app --init-groups --inh-caps=-all "$@"
    fi
    # Some network shares and locked-down containers do not allow this. Keep the app working.
    stop_if_read_only "$data"
    echo "Could not hand $data to the app user, so the app is running as root." >&2
else
    stop_if_read_only "${DATA_DIR:-/data}"
fi
exec "$@"
