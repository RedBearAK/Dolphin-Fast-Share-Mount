"""unmount-all and stacked mounts.

umount takes the topmost mount at a path. unmount-all lists every path that
has a CIFS line in the mount table, so it must check, as unmount does, that
the topmost mount there is still the share before unmounting it.

SPDX-License-Identifier: GPL-3.0-or-later
"""

import os
import subprocess
import tempfile
import unittest

from support import HELPER

# Sourced like tests/test_helper.py; umount, timeout and log are stubs that
# report to file descriptor 9 (stdout of the test shell).
PRELUDE = ('source "$HELPER"; logger() { :; }; exec 9>&1; '
           'timeout() { shift; "$@"; }; umount() { echo "UMOUNT ${*: -1}" >&9; }; '
           'log() { echo "LOG $*" >&9; }; require_root() { :; }; check_target_uid() { :; }; ')


def mountinfo_line(number: int, path: str, fstype: str, source: str) -> str:
    return f"{number} 30 0:{number} / {path} rw,nosuid,nodev,relatime - {fstype} {source} rw,vers=3.1.1\n"


class UnmountAllStackTests(unittest.TestCase):
    def test_path_with_another_mount_on_top_is_skipped(self):
        with tempfile.TemporaryDirectory() as base:
            docs = f"{base}/1000/nas/Docs"
            photos = f"{base}/1000/nas/Photos"
            archive = f"{base}/1000/backup.example/Archive"
            music = f"{base}/1000/media.example/Music"
            stranger = f"{base}/1001/nas/Docs"
            for path in (docs, photos, archive, music, stranger):
                os.makedirs(path)
            table = os.path.join(base, "mountinfo")
            with open(table, "w", encoding="utf-8") as handle:
                handle.write(mountinfo_line(22, "/", "btrfs", "/dev/sda2"))
                handle.write(mountinfo_line(100, docs, "cifs", "//nas/Docs"))
                handle.write(mountinfo_line(101, archive, "cifs", "//backup.example/Archive"))
                handle.write(mountinfo_line(102, stranger, "cifs", "//nas/Docs"))
                handle.write(mountinfo_line(103, photos, "smb3", "//nas/Photos"))
                handle.write(mountinfo_line(104, music, "cifs", "//media.example/Music"))
                handle.write(mountinfo_line(105, archive, "tmpfs", "tmpfs"))
            result = subprocess.run(
                ["bash", "-c", PRELUDE + 'MOUNT_BASE="$1"; MOUNTINFO="$2"; cmd_unmount_all --uid 1000',
                 "test", base, table],
                capture_output=True, text=True, env=dict(os.environ, HELPER=HELPER),
                timeout=60, check=False)

        unmounted = [line.split(" ", 1)[1] for line in result.stdout.splitlines()
                     if line.startswith("UMOUNT ")]
        self.assertEqual(sorted(unmounted), sorted([docs, photos, music]))
        self.assertNotIn(archive, unmounted)
        self.assertNotIn(stranger, unmounted)

        self.assertEqual(result.returncode, 14, result.stderr)
        code, message, detail = result.stderr.rstrip("\n").split("\t")
        self.assertEqual(code, "EBUSY")
        self.assertIn("1 mount(s)", message)
        self.assertIn(f"{archive}: Another file system is mounted over the share", detail)
        self.assertIn(f"LOG warning not unmounting '{archive}': the top mount there is 'tmpfs'",
                      result.stdout)


if __name__ == "__main__":
    unittest.main()

# End of File #
