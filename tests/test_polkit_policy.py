"""Tests for the polkit policy, the unmount helper and how the user side uses them.

pkexec picks a polkit action by the path of the program it runs. Mounting
runs fast-share-mount-helper, whose action asks for the admin password;
unmounting runs fast-share-mount-unmount-helper, a separate program that
accepts only the unmount commands, whose action lets a local, active session
through. The two actions differ by path, so the choice holds on any polkit.

SPDX-License-Identifier: GPL-3.0-or-later
"""

import io
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ElementTree
from unittest import mock

from support import INSTALLER, ROOT, UNINSTALLER, load_user_side

fsm = load_user_side()

POLICY_NAME = "io.github.redbearak.dolphin-fast-share-mount.policy"
POLICY_TEMPLATE = os.path.join(ROOT, "polkit", POLICY_NAME + ".in")
UNMOUNT_HELPER = os.path.join(ROOT, "libexec", "fast-share-mount-unmount-helper")
MOUNT_ACTION = "io.github.redbearak.dolphin-fast-share-mount.mount"
UNMOUNT_ACTION = "io.github.redbearak.dolphin-fast-share-mount.unmount"
PATH_KEY = "org.freedesktop.policykit.exec.path"
ARGV_KEY = "org.freedesktop.policykit.exec.argv1"
APP_ID = "dolphin-fast-share-mount"


def actions(path: str = POLICY_TEMPLATE) -> dict:
    """Action id -> action element."""
    root = ElementTree.parse(path).getroot()
    return {action.get("id"): action for action in root.findall("action")}


def annotations(action) -> dict:
    found = {}
    for annotate in action.findall("annotate"):
        key = annotate.get("key")
        if key in found:
            raise AssertionError(f"action '{action.get('id')}' repeats the annotation '{key}'")
        found[key] = annotate.text
    return found


def defaults(action) -> tuple:
    return tuple(action.find(f"defaults/{name}").text
                 for name in ("allow_any", "allow_inactive", "allow_active"))


class PolicyTemplate(unittest.TestCase):
    def test_two_actions(self):
        self.assertEqual(set(actions()), {MOUNT_ACTION, UNMOUNT_ACTION})

    def test_no_argv1_annotation(self):
        # polkit before 0.107 ignores exec.argv1: an action told apart only by
        # it would match every call on its path there.
        for action_id, action in actions().items():
            with self.subTest(action=action_id):
                self.assertNotIn(ARGV_KEY, annotations(action))
        with open(POLICY_TEMPLATE, encoding="utf-8") as handle:
            self.assertNotIn(f'key="{ARGV_KEY}"', handle.read())

    def test_paths(self):
        found = actions()
        self.assertEqual(annotations(found[MOUNT_ACTION]).get(PATH_KEY), "@HELPER@")
        self.assertEqual(annotations(found[UNMOUNT_ACTION]).get(PATH_KEY), "@UNMOUNT_HELPER@")

    def test_no_two_actions_share_a_path(self):
        # The fence: on any polkit an action is chosen by the program's path.
        paths = [annotations(action).get(PATH_KEY) for action in actions().values()]
        self.assertNotIn(None, paths)
        self.assertEqual(len(paths), len(set(paths)))

    def test_mount_asks(self):
        self.assertEqual(defaults(actions()[MOUNT_ACTION]), ("auth_admin", "auth_admin", "auth_admin_keep"))

    def test_unmount_allowed_in_an_active_session_only(self):
        # install.sh fills in "yes" or "auth_admin_keep" (see FolderChain).
        self.assertEqual(defaults(actions()[UNMOUNT_ACTION]), ("auth_admin", "auth_admin", "@UNMOUNT_ACTIVE@"))

    def test_every_action_has_a_message(self):
        for action_id, action in actions().items():
            with self.subTest(action=action_id):
                self.assertTrue((action.findtext("message") or "").strip())
                self.assertTrue((action.findtext("description") or "").strip())

    def test_user_side_names_actions_in_the_file(self):
        self.assertEqual({fsm.POLKIT_ACTION, fsm.POLKIT_UNMOUNT_ACTION}, set(actions()))
        self.assertEqual(fsm.POLKIT_ACTION, MOUNT_ACTION)


class UnmountHelper(unittest.TestCase):
    """The unmount helper with @HELPER@ pointing at a stub that records its argv."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        folder = self.tmp.name
        self.record = os.path.join(folder, "argv")
        self.stub = os.path.join(folder, "main helper")
        with open(self.stub, "w", encoding="utf-8") as handle:
            handle.write(f"#!/bin/bash\nprintf '%s\\0' \"$@\" > '{self.record}'\n")
        os.chmod(self.stub, 0o755)
        with open(UNMOUNT_HELPER, encoding="utf-8") as handle:
            source = handle.read()
        self.assertEqual(source.count("@HELPER@"), 1)
        self.program = os.path.join(folder, "unmount helper")
        with open(self.program, "w", encoding="utf-8") as handle:
            handle.write(source.replace("@HELPER@", self.stub))
        os.chmod(self.program, 0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def run_program(self, *args):
        return subprocess.run([self.program, *args], capture_output=True, text=True,
                              timeout=30, check=False, stdin=subprocess.DEVNULL)

    def test_unmount_verbs_pass_through_unchanged(self):
        cases = [
            ["unmount", "--uid", "1000", "--path", "/run/dolphin-fast-share-mount/1000/nas/My Share"],
            ["unmount-all", "--uid", "1000", "--lazy"],
            ["unmount", "-", "--path", " leading space", "two\nlines", "", "--uid"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                if os.path.exists(self.record):
                    os.remove(self.record)
                result = self.run_program(*argv)
                self.assertEqual(result.returncode, 0, result.stderr)
                with open(self.record, encoding="utf-8") as handle:
                    self.assertEqual(handle.read().split("\0")[:-1], argv)

    def test_other_commands_are_refused(self):
        for argv in (["mount", "--uid", "1000"], ["--version"], [], ["unmount "], ["UNMOUNT"],
                     ["unmount-allx"], ["unmount\n", "--uid", "1000"], ["version"], ["-unmount"]):
            with self.subTest(argv=argv):
                result = self.run_program(*argv)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertTrue(result.stderr.startswith("EUSAGE\t"), result.stderr)
                self.assertEqual(len(result.stderr.rstrip("\n").split("\t")), 3)
                self.assertFalse(os.path.exists(self.record), "the main helper was started")


class InstalledFiles(unittest.TestCase):
    """The unmount helper is installed, listed and removed like the helper."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dest = self.tmp.name
        self.env = {"DESTDIR": self.dest, "PATH": "/usr/local/bin:/usr/bin:/bin",
                    "HOME": self.dest, "FAST_SHARE_MOUNT_NO_SYSLOG": "1"}

    def tearDown(self):
        self.tmp.cleanup()

    def script(self, path, *args):
        result = subprocess.run([path, *args], capture_output=True, text=True, env=self.env,
                                stdin=subprocess.DEVNULL, timeout=120, check=False)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result

    def staged(self, path: str) -> str:
        return os.path.join(self.dest, path.lstrip("/"))

    def test_both_prefixes(self):
        for prefix in ("/usr/local", "/usr"):
            with self.subTest(prefix=prefix):
                helper = f"{prefix}/libexec/fast-share-mount-helper"
                unmount_helper = f"{prefix}/libexec/fast-share-mount-unmount-helper"
                self.script(INSTALLER, "--system-only", "--prefix", prefix)
                info = os.stat(self.staged(unmount_helper))
                self.assertEqual(stat.S_IMODE(info.st_mode), 0o755)
                self.assertEqual(stat.S_IMODE(os.stat(self.staged(helper)).st_mode), 0o755)
                with open(self.staged(unmount_helper), encoding="utf-8") as handle:
                    text = handle.read()
                self.assertIn(f'exec "{helper}" "$@"', text)
                self.assertNotIn("@HELPER@", text)
                with open(self.staged(f"{prefix}/share/{APP_ID}/installed-files.txt"),
                          encoding="utf-8") as handle:
                    self.assertIn(unmount_helper, handle.read().split("\n"))
                policy = actions(self.staged(f"/usr/share/polkit-1/actions/{POLICY_NAME}"))
                self.assertEqual(annotations(policy[MOUNT_ACTION])[PATH_KEY], helper)
                self.assertEqual(annotations(policy[UNMOUNT_ACTION])[PATH_KEY], unmount_helper)
                # A staged install writes the password-free policy.
                self.assertEqual(defaults(policy[UNMOUNT_ACTION]), ("auth_admin", "auth_admin", "yes"))
                self.assertEqual(defaults(policy[MOUNT_ACTION]), ("auth_admin", "auth_admin", "auth_admin_keep"))
                self.script(UNINSTALLER, "--system-only", "--prefix", prefix)
                self.assertFalse(os.path.lexists(self.staged(unmount_helper)))
                self.assertFalse(os.path.lexists(self.staged(helper)))

    def test_other_prefix_keeps_its_unmount_helper(self):
        self.script(INSTALLER, "--system-only", "--prefix", "/usr/local")
        self.script(INSTALLER, "--system-only", "--prefix", "/usr")
        self.script(UNINSTALLER, "--system-only", "--prefix", "/usr/local")
        self.assertFalse(os.path.lexists(self.staged("/usr/local/libexec/fast-share-mount-unmount-helper")))
        self.assertTrue(os.path.exists(self.staged("/usr/libexec/fast-share-mount-unmount-helper")))
        self.assertTrue(os.path.exists(self.staged(f"/usr/share/polkit-1/actions/{POLICY_NAME}")))

    def test_removed_without_a_file_list(self):
        self.script(INSTALLER, "--system-only")
        os.remove(self.staged(f"/usr/local/share/{APP_ID}/installed-files.txt"))
        self.script(UNINSTALLER, "--system-only")
        self.assertFalse(os.path.lexists(self.staged("/usr/local/libexec/fast-share-mount-unmount-helper")))


def installer_shell(script: str, *args: str):
    """Run SCRIPT in bash with install.sh's functions loaded."""
    return subprocess.run(["bash", "-c", 'source "$INSTALLER"; ' + script, "test", *args],
                          capture_output=True, text=True, timeout=60, check=False,
                          env=dict(os.environ, INSTALLER=INSTALLER), stdin=subprocess.DEVNULL)


def root_only(path: str) -> bool:
    info = os.stat(path)
    return info.st_uid == 0 and not info.st_mode & 0o022


class FolderChain(unittest.TestCase):
    """install.sh's decision: may unmount go without the password?"""

    CHECK = 'status=0; unsafe_folder "$1" || status=$?; echo "status=$status"'
    SETTINGS = 'unmount_settings "$1" "$2"; echo "$UNMOUNT_LIBEXEC $UNMOUNT_ACTIVE"'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = os.path.realpath(self.tmp.name)
        if os.geteuid() == 0:
            self.skipTest("runs as root: scratch folders are owned by root")

    def tearDown(self):
        self.tmp.cleanup()

    def need_root_chain(self, path):
        folder = path
        while True:
            if not root_only(folder):
                self.skipTest(f"'{folder}' is not root-only on this machine")
            if folder == "/":
                break
            folder = os.path.dirname(folder)

    def test_root_only_chain(self):
        resolved = os.path.realpath("/usr/bin")
        self.need_root_chain(resolved)
        result = installer_shell(self.CHECK, resolved)
        self.assertEqual(result.stdout, "status=0\n")
        result = installer_shell(self.SETTINGS, "", "/usr/bin")
        self.assertEqual((result.stdout, result.stderr), (f"{resolved} yes\n", ""))

    def test_user_owned_folder(self):
        libexec = os.path.join(self.folder, "prefix", "libexec")
        os.makedirs(libexec)
        result = installer_shell(self.CHECK, libexec)
        self.assertEqual(result.stdout, f"{libexec}\nstatus=1\n")
        result = installer_shell(self.SETTINGS, "", libexec)
        self.assertEqual(result.stdout, f"{libexec} auth_admin_keep\n")
        self.assertIn(f"'{libexec}' can be changed by a user other than root", result.stderr)
        self.assertIn("./install.sh is run again", result.stderr)
        self.assertEqual(result.stderr.count("\n"), 1)

    def test_loose_modes(self):
        # stat is replaced for one folder: a root-owned folder with a loose
        # mode cannot be made without root.
        resolved = os.path.realpath("/usr/bin")
        self.need_root_chain(resolved)
        loose = os.path.dirname(resolved)
        for mode, expected in (("755", "status=0\n"), ("775", f"{loose}\nstatus=1\n"),
                               ("1777", f"{loose}\nstatus=1\n"), ("757", f"{loose}\nstatus=1\n")):
            with self.subTest(mode=mode):
                result = subprocess.run(
                    ["bash", "-c", 'source "$INSTALLER"; stat() { if [[ ${!#} == "$LOOSE_DIR" ]]; then '
                     'echo "0 $LOOSE"; else command stat "$@"; fi; }; ' + self.CHECK, "test", resolved],
                    capture_output=True, text=True, timeout=60, check=False, stdin=subprocess.DEVNULL,
                    env=dict(os.environ, INSTALLER=INSTALLER, LOOSE=mode, LOOSE_DIR=loose))
                self.assertEqual(result.stdout, expected, result.stderr)

    def test_simple_folder_rule_ignores_the_locale(self):
        accepted = ["/usr/libexec", "/usr/lib-x86_64+1.2/libexec"]
        refused = ["/usr/caf\u00e9/libexec", "/usr//libexec", "/usr/./libexec", "/usr/../libexec",
                   "usr/libexec", "/usr/new\nline/libexec", "/usr/[ab]/libexec", "/"]
        for locale in ("C", "C.UTF-8", "en_US.UTF-8"):
            for path in accepted + refused:
                with self.subTest(locale=locale, path=path):
                    result = subprocess.run(
                        ["bash", "-c", 'source "$INSTALLER"; is_simple_folder "$1" && echo accepted || echo refused',
                         "test", path], capture_output=True, text=True, timeout=60, check=False,
                        env=dict(os.environ, INSTALLER=INSTALLER, LC_ALL=locale), stdin=subprocess.DEVNULL)
                    self.assertEqual(result.stdout, "accepted\n" if path in accepted else "refused\n")

    def test_unresolvable_folder(self):
        missing = os.path.join(self.folder, "gone", "deeper", "libexec")
        result = installer_shell(self.SETTINGS, "", missing)
        self.assertEqual(result.stdout, f"{missing} auth_admin_keep\n")
        self.assertIn(f"could not resolve '{missing}'", result.stderr)

    def test_staged_install_does_not_look(self):
        libexec = os.path.join(self.folder, "libexec")
        os.makedirs(libexec)
        result = installer_shell(self.SETTINGS, "/some/staging", libexec)
        self.assertEqual((result.stdout, result.stderr), (f"{libexec} yes\n", ""))


class LinkedPrefix(unittest.TestCase):
    """A libexec folder reached through two symbolic links.

    Layout: <base>/first -> <base>/stage/hop, <base>/stage/hop -> <base>/real,
    and the files really live in <base>/real/libexec. The installer runs
    staged (no root), with its decision called as for a real install on the
    written path <base>/first/libexec; stat is replaced so that every folder
    counts as root-only except the one a test loosens.
    """

    def setUp(self):
        if os.geteuid() == 0:
            self.skipTest("runs as root")
        self.tmp = tempfile.TemporaryDirectory()
        self.base = os.path.realpath(self.tmp.name)
        self.dest = os.path.join(self.base, "dest")
        self.real = os.path.join(self.base, "real")
        os.makedirs(os.path.join(self.real, "libexec"))
        os.makedirs(os.path.join(self.base, "stage"))
        os.makedirs(self.dest)
        os.symlink(self.real, os.path.join(self.base, "stage", "hop"))
        os.symlink(os.path.join(self.base, "stage", "hop"), os.path.join(self.base, "first"))
        self.written = os.path.join(self.base, "first", "libexec")

    def tearDown(self):
        self.tmp.cleanup()

    def install(self, loose_dir: str = "", loose: str = ""):
        script = ('source "$INSTALLER"; '
                  'stat() { if [[ ${!#} == "$LOOSE_DIR" ]]; then echo "$LOOSE"; else echo "0 755"; fi; }; '
                  'eval "real_$(declare -f unmount_settings)"; '
                  'unmount_settings() { real_unmount_settings "" "$WRITTEN"; }; install_system')
        result = subprocess.run(
            ["bash", "-c", script, "test"], capture_output=True, text=True, timeout=120, check=False,
            stdin=subprocess.DEVNULL,
            env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": self.dest, "DESTDIR": self.dest,
                 "FAST_SHARE_MOUNT_NO_SYSLOG": "1", "INSTALLER": INSTALLER, "WRITTEN": self.written,
                 "LOOSE_DIR": loose_dir, "LOOSE": loose})
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        policy_path = os.path.join(self.dest, "usr/share/polkit-1/actions", POLICY_NAME)
        with open(os.path.join(self.dest, "usr/local/libexec/fast-share-mount-unmount-helper"),
                  encoding="utf-8") as handle:
            unmount_text = handle.read()
        return actions(policy_path), unmount_text, result.stderr

    def assert_resolved_paths(self, policy, unmount_text):
        resolved = os.path.join(self.real, "libexec")
        self.assertEqual(annotations(policy[UNMOUNT_ACTION])[PATH_KEY],
                         f"{resolved}/fast-share-mount-unmount-helper")
        self.assertIn(f'exec "{resolved}/fast-share-mount-helper" "$@"', unmount_text)
        # Mounting is unchanged: the mount action names the written prefix.
        self.assertEqual(annotations(policy[MOUNT_ACTION])[PATH_KEY],
                         "/usr/local/libexec/fast-share-mount-helper")
        for link in (os.path.join(self.base, "first"), os.path.join(self.base, "stage")):
            self.assertNotIn(link, annotations(policy[UNMOUNT_ACTION])[PATH_KEY])
            self.assertNotIn(link, unmount_text)

    def test_resolved_folder_with_unusable_characters(self):
        for name, usable in (("per%cent", False), ("semi;colon", False), ("both&and|bar", False),
                             ("tick`mark", False), ("an<odd>folder", False), ("with space", False),
                             ("caf\u00e9", False), ("it's", False), ("this&that", False),
                             ("plain-name_ok.2", True), ("lib+x86_64.v2-build_3", True)):
            with self.subTest(name=name):
                target = os.path.join(self.base, name)
                os.makedirs(os.path.join(target, "libexec"))
                link = os.path.join(self.base, "odd")
                if os.path.lexists(link):
                    os.remove(link)
                os.symlink(target, link)
                self.written = os.path.join(link, "libexec")
                shutil.rmtree(self.dest)
                os.makedirs(self.dest)
                policy, unmount_text, warnings = self.install()
                # The policy parsed (actions() reads it as XML) and kept both actions.
                self.assertEqual(set(policy), {MOUNT_ACTION, UNMOUNT_ACTION})
                for path in ("usr/local/libexec/fast-share-mount-helper",
                             "usr/local/libexec/fast-share-mount-unmount-helper",
                             f"usr/share/polkit-1/actions/{POLICY_NAME}",
                             f"usr/local/share/{APP_ID}/uninstall.sh",
                             f"usr/local/share/{APP_ID}/installed-files.txt"):
                    self.assertTrue(os.path.exists(os.path.join(self.dest, path)), path)
                folder = os.path.join(target, "libexec") if usable else self.written
                self.assertEqual(annotations(policy[UNMOUNT_ACTION])[PATH_KEY],
                                 f"{folder}/fast-share-mount-unmount-helper")
                self.assertIn(f'exec "{folder}/fast-share-mount-helper" "$@"', unmount_text)
                if usable:
                    self.assertEqual(defaults(policy[UNMOUNT_ACTION])[2], "yes")
                    self.assertEqual(warnings, "")
                else:
                    self.assertEqual(defaults(policy[UNMOUNT_ACTION])[2], "auth_admin_keep")
                    self.assertIn(f"'{target}/libexec' (where '{self.written}' leads) has characters "
                                  "other than ASCII letters", warnings)
                    self.assertIn("unmount will keep asking for the password", warnings)
                    self.assertEqual(warnings.count("\n"), 1)

    def test_root_only_target(self):
        policy, unmount_text, warnings = self.install()
        self.assert_resolved_paths(policy, unmount_text)
        self.assertEqual(defaults(policy[UNMOUNT_ACTION]), ("auth_admin", "auth_admin", "yes"))
        self.assertNotIn("other than root", warnings)

    def test_user_writable_target(self):
        policy, unmount_text, warnings = self.install(self.real, "1000 755")
        self.assert_resolved_paths(policy, unmount_text)
        self.assertEqual(defaults(policy[UNMOUNT_ACTION]), ("auth_admin", "auth_admin", "auth_admin_keep"))
        self.assertIn(f"'{self.real}' can be changed by a user other than root", warnings)

    def test_sticky_world_writable_ancestor(self):
        policy, unmount_text, warnings = self.install(self.base, "0 1777")
        self.assert_resolved_paths(policy, unmount_text)
        self.assertEqual(defaults(policy[UNMOUNT_ACTION]), ("auth_admin", "auth_admin", "auth_admin_keep"))
        self.assertIn(f"'{self.base}' can be changed by a user other than root", warnings)


class UserSideChoice(unittest.TestCase):
    """Which program pkexec or sudo runs for each command."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = os.path.realpath(self.tmp.name)
        self.helper = os.path.join(self.folder, "fast-share-mount-helper")
        self.unmount_helper = os.path.join(self.folder, "fast-share-mount-unmount-helper")
        for path in (self.helper, self.unmount_helper):
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("#!/bin/bash\n")
            os.chmod(path, 0o755)
        self.log = mock.Mock()

    def tearDown(self):
        self.tmp.cleanup()

    def first_argv(self, args, trusted=True, available=("pkexec", "sudo", "ksshaskpass")):
        elevator = fsm.Elevator(self.log)
        done = subprocess.CompletedProcess([], 0, "UNMOUNTED\t/m\n", "")
        secure = (lambda path: None) if trusted else fsm.is_root_secure
        with mock.patch.object(fsm, "run", return_value=done) as ran, \
                mock.patch.object(fsm, "which", lambda name: f"/usr/bin/{name}" if name in available else None), \
                mock.patch.object(fsm, "is_root_secure", side_effect=secure):
            elevator.run_helper(self.helper, list(args))
        return ran.call_args_list[0].args[0]

    def test_unmount_through_pkexec_uses_the_unmount_helper(self):
        for args in (["unmount", "--uid", "1000", "--path", "/run/dolphin-fast-share-mount/1000/nas/Docs"], ["unmount-all", "--uid", "1000"]):
            with self.subTest(args=args):
                self.assertEqual(self.first_argv(args), ["/usr/bin/pkexec", self.unmount_helper, *args])

    def test_unmount_helper_through_a_link_is_given_resolved(self):
        linked = os.path.join(self.folder, "linked")
        os.symlink(self.folder, linked)
        self.helper = os.path.join(linked, "fast-share-mount-helper")
        self.assertEqual(self.first_argv(["unmount", "--uid", "1000"]),
                         ["/usr/bin/pkexec", self.unmount_helper, "unmount", "--uid", "1000"])

    def test_absent_unmount_helper_falls_back(self):
        os.remove(self.unmount_helper)
        self.assertEqual(self.first_argv(["unmount-all", "--uid", "1000"]),
                         ["/usr/bin/pkexec", self.helper, "unmount-all", "--uid", "1000"])
        self.log.info.assert_called_once()
        self.assertIn(f"'{self.helper}'", self.log.info.call_args.args[0])

    def test_wrongly_owned_unmount_helper_falls_back(self):
        if os.geteuid() == 0:
            self.skipTest("runs as root: the test files are owned by root")
        self.assertEqual(self.first_argv(["unmount", "--uid", "1000"], trusted=False),
                         ["/usr/bin/pkexec", self.helper, "unmount", "--uid", "1000"])
        self.log.warning.assert_called_once()
        self.assertIn("other than root", self.log.warning.call_args.args[0])

    def test_unexecutable_unmount_helper_falls_back(self):
        os.chmod(self.unmount_helper, 0o644)
        self.assertEqual(self.first_argv(["unmount", "--uid", "1000"]),
                         ["/usr/bin/pkexec", self.helper, "unmount", "--uid", "1000"])
        self.log.warning.assert_called_once()
        self.assertIn(f"'{self.unmount_helper}' is not executable", self.log.warning.call_args.args[0])

    def test_mount_uses_the_helper(self):
        self.assertEqual(self.first_argv(["mount", "--uid", "1000", "--host", "nas"]),
                         ["/usr/bin/pkexec", self.helper, "mount", "--uid", "1000", "--host", "nas"])

    def test_sudo_uses_the_helper(self):
        self.assertEqual(self.first_argv(["unmount", "--uid", "1000"], available=("sudo", "ksshaskpass")),
                         ["/usr/bin/sudo", "-A", "--", self.helper, "unmount", "--uid", "1000"])

    def test_sudo_after_pkexec_without_agent_uses_the_helper(self):
        elevator = fsm.Elevator(self.log)
        replies = [subprocess.CompletedProcess([], 127, "", "No authentication agent found.\n"),
                   subprocess.CompletedProcess([], 0, "UNMOUNTED\t/m\n", "")]
        with mock.patch.object(fsm, "run", side_effect=replies) as ran, \
                mock.patch.object(fsm, "which", lambda name: f"/usr/bin/{name}"), \
                mock.patch.object(fsm, "is_root_secure", return_value=None):
            elevator.run_helper(self.helper, ["unmount", "--uid", "1000"])
        self.assertEqual(ran.call_args_list[0].args[0][1], self.unmount_helper)
        self.assertEqual(ran.call_args_list[1].args[0][:4], ["/usr/bin/sudo", "-A", "--", self.helper])


class CheckOutput(unittest.TestCase):
    UNMOUNT_HELPER = "/usr/libexec/fast-share-mount-unmount-helper"

    @staticmethod
    def verbose(active: str = "yes", path: str = UNMOUNT_HELPER) -> str:
        """pkaction --verbose output in the format of polkit 128."""
        return (f"{UNMOUNT_ACTION}:\n"
                "  description:       Unmount network shares this tool mounted for you\n"
                "  message:           Authentication is required to unmount a network share\n"
                "  vendor:            Dolphin-Fast-Share-Mount\n"
                "  vendor_url:        https://github.com/RedBearAK/Dolphin-Fast-Share-Mount\n"
                "  icon:              folder-network\n"
                "  implicit any:      auth_admin\n"
                "  implicit inactive: auth_admin\n"
                f"  implicit active:   {active}\n"
                f"  annotation:        org.freedesktop.policykit.exec.path -> {path}\n\n")

    def row(self, unmount_output: str | None, unmount_helper: tuple = (UNMOUNT_HELPER, None)) -> str:
        def fake_run(argv, **_kwargs):
            if argv[0].endswith("pkaction"):
                if argv[-1] == UNMOUNT_ACTION:
                    if unmount_output is None:
                        return subprocess.CompletedProcess(argv, 1, "", "No action with action id")
                    return subprocess.CompletedProcess(argv, 0, unmount_output, "")
                return subprocess.CompletedProcess(argv, 0, "", "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with mock.patch.object(fsm, "run", side_effect=fake_run), \
                mock.patch.object(fsm, "which", lambda name: f"/usr/bin/{name}"), \
                mock.patch.object(fsm, "find_helper", return_value=("/usr/libexec/fast-share-mount-helper", None)), \
                mock.patch.object(fsm, "find_unmount_helper", return_value=unmount_helper), \
                mock.patch.object(fsm, "PasswordStore"), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            fsm.App(fsm.build_parser().parse_args(["check"])).cmd_check()
        lines = [line for line in out.getvalue().splitlines() if "Unmount without password" in line]
        self.assertEqual(len(lines), 1, out.getvalue())
        return lines[0]

    def test_ready(self):
        line = self.row(self.verbose())
        self.assertIn(" ok ", line)
        self.assertIn(self.UNMOUNT_HELPER, line)

    def test_action_that_asks(self):
        line = self.row(self.verbose(active="auth_admin_keep"))
        self.assertNotIn(" ok ", line)
        self.assertIn("asks (install.sh's warning said why", line)

    def test_action_names_another_program(self):
        other = "/usr/local/libexec/fast-share-mount-unmount-helper"
        line = self.row(self.verbose(path=other))
        self.assertNotIn(" ok ", line)
        self.assertIn(f"the polkit action names another program: '{other}'", line)

    def test_link_and_resolved_path_are_the_same_program(self):
        with tempfile.TemporaryDirectory() as scratch:
            real = os.path.join(os.path.realpath(scratch), "real")
            os.makedirs(real)
            program = os.path.join(real, "fast-share-mount-unmount-helper")
            with open(program, "w", encoding="utf-8") as handle:
                handle.write("#!/bin/bash\n")
            linked = os.path.join(os.path.realpath(scratch), "linked")
            os.symlink(real, linked)
            line = self.row(self.verbose(path=program),
                            (os.path.join(linked, "fast-share-mount-unmount-helper"), None))
        self.assertIn(" ok ", line)
        self.assertNotIn("another program", line)

    def test_unreadable_output(self):
        for output in ("", "something else entirely\n", self.verbose().replace("implicit active", "active"),
                       self.verbose().replace("annotation:", "note:")):
            with self.subTest(output=output):
                line = self.row(output)
                self.assertNotIn(" ok ", line)
                self.assertIn("unknown", line)

    def test_old_install(self):
        line = self.row(None, (None, None))
        self.assertIn("unmount helper not installed", line)
        self.assertIn("polkit unmount action not installed", line)
        self.assertIn("./install.sh", line)

    def test_unsafe_unmount_helper(self):
        line = self.row(self.verbose(), (None, "/srv/shared/libexec can be changed by a user other than root"))
        self.assertIn("other than root", line)
        self.assertNotIn("polkit unmount action not installed", line)
        self.assertIn("./install.sh", line)


if __name__ == "__main__":
    unittest.main()

# End of File #
