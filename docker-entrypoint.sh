#!/bin/sh
# Earlier versions ran as root, so their volumes belong to root. Hand the data
# to the app's own user, then continue without root.
set -e

as_app() { setpriv --reuid=app --regid=app --init-groups --inh-caps=-all "$@"; }

if [ "$(id -u)" = 0 ]; then
    data="${DATA_DIR:-/data}"
    mkdir -p "$data/feeds" "$data/uploads"
    if as_app true 2>/dev/null; then
        find "$data" ! -user app -exec chown -h app:app {} + 2>/dev/null || true
        if [ -z "$(as_app find "$data" \( ! -writable -o ! -readable \) ! -type l -print 2>&1 | head -n 1)" ]; then
            exec setpriv --reuid=app --regid=app --init-groups --inh-caps=-all "$@"
        fi
    fi
    # Some network shares and locked-down containers do not allow this. Keep the app working.
    echo "Could not hand $data to the app user, so the app is running as root." >&2
fi
exec "$@"
