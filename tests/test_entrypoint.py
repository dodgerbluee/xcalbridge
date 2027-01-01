"""The container's start script, with the commands that need root replaced by stand-ins."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).parent.parent / "docker-entrypoint.sh"
STAND_INS = {
    # Root, and an app user that owns nothing yet
    "id": 'case "$*" in "-u app") echo 4242;; *) echo 0;; esac',
    "setpriv": 'while case "$1" in --*) true;; *) false;; esac; do shift; done; exec "$@"',
    "chown": 'shift 2; printf "%s\\n" "$@" >> "$CHOWNED"',
    # Whoever runs the test stands in for root as the owner of earlier files
    "find": 'for part; do shift; [ "$last$part" != -user0 ] || part="$(/usr/bin/id -u)"; last="$part"; '
            'set -- "$@" "$part"; done; exec /usr/bin/find "$@"',
    "stat": 'case "$3" in */mounted*) case "$2" in %u:%g) echo "$OWNER";; *) echo "$ROOT/mounted";; esac;; *) echo /;; esac',
}


@unittest.skipUnless(sys.platform == "linux", "The script runs on Linux")
class EntrypointTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / "bin").mkdir()
        for name, body in STAND_INS.items():
            path = self.root / "bin" / name
            path.write_text(f"#!/bin/sh\n{body}\n")
            path.chmod(0o755)
        self.data = self.root / "mounted" / "data"
        self.data.mkdir(parents=True)

    def folder(self, *parts, holds=()):
        path = self.root.joinpath(*parts)
        path.mkdir(parents=True, exist_ok=True)
        for name in holds:
            (path / name).touch()
        return path

    def start(self, data=None, owner=""):
        """Return the paths that were handed to the app, and what the script said."""
        log = self.root / "chowned"
        log.touch()
        ran = subprocess.run(
            ["sh", str(SCRIPT), "echo", "the app", "--", "started"], capture_output=True, text=True, timeout=30,
            env={"PATH": f"{self.root}/bin:{os.environ['PATH']}", "DATA_DIR": str(data or self.data),
                 "CHOWNED": str(log), "ROOT": str(self.root), "OWNER": owner})
        if owner:
            self.assertEqual((ran.returncode, ran.stdout), (1, ""))
            return set(), ran.stderr
        self.assertEqual((ran.returncode, ran.stdout), (0, "the app -- started\n"), ran.stderr)
        return set(log.read_text().split("\n")) - {""}, ran.stderr

    def test_plain_folders(self):
        chowned, said = self.start()
        self.assertEqual(chowned, {str(self.data / "feeds"), str(self.data / "uploads")})
        self.assertEqual(said, "")

    def test_only_what_the_app_writes_changes_owner(self):
        mine = {self.data: ["db.sqlite", "db.sqlite-wal", "db.sqlite-shm", "db.sqlite.before-v3", "venue_cache.json",
                            "secret.key"],
                self.data / "feeds": ["a.ics", "x1.tmp"], self.data / "uploads": ["a.xlsx", "a.csv", "a b.pdf"]}
        others = {self.data: ["docker-compose.yml", ".env", "other.sqlite"], self.data / "feeds": ["notes.txt"],
                  self.data / "postgres": ["db.sqlite", "PG_VERSION"], self.data / "uploads" / "deeper": ["a.pdf"]}
        for folders in (mine, others):
            for folder, names in folders.items():
                self.folder(folder, holds=names)
        chowned, said = self.start()
        self.assertEqual(chowned, {str(folder / name) for folder, names in mine.items() for name in names}
                         | {str(self.data / "feeds"), str(self.data / "uploads")})
        self.assertEqual(said, "")

    def test_the_known_folders_may_be_links(self):
        feeds = self.folder("mounted", "feeds", holds=["a.ics"])
        uploads = self.folder("mounted", "my uploads", holds=["a.csv"])
        (self.data / "feeds").symlink_to(feeds)
        (self.data / "uploads").symlink_to(uploads)
        link = self.root / "link"
        link.symlink_to(self.data)
        chowned, said = self.start(link)
        self.assertEqual(chowned, {str(path) for path in (feeds, feeds / "a.ics", uploads, uploads / "a.csv")})
        self.assertEqual(said, "")

    def test_no_other_link_is_followed(self):
        other = self.folder("mounted", "other", holds=["a.ics", "db.sqlite"])
        (self.data / "photos").symlink_to(other)
        (self.data / "feeds").mkdir()
        (self.data / "feeds" / "deeper.ics").symlink_to(other / "a.ics")
        chowned, _ = self.start()
        self.assertEqual(chowned, {str(self.data / "feeds"), str(self.data / "uploads")})

    def test_a_link_to_the_system_is_left_alone(self):
        system = self.folder("etc", holds=["a.csv"])
        (self.data / "uploads").symlink_to(system)
        chowned, said = self.start()
        self.assertFalse([path for path in chowned if path.startswith(str(system))])
        self.assertIn("not a mounted folder", said)

    @unittest.skipIf(os.geteuid() == 0, "Root can write everywhere")
    def test_data_it_may_not_write_to_is_explained(self):
        """Such as an upgraded volume in a container without any capabilities."""
        self.data.chmod(0o555)
        self.addCleanup(self.data.chmod, 0o755)
        self.assertIn('user: "10001:10001"', self.start(owner="10001:10001")[1])
        self.assertIn('without "user:"', self.start(owner="0:0")[1])


if __name__ == "__main__":
    unittest.main()
