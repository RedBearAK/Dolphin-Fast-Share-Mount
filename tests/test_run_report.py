"""Tests for the summary of a run over several shares (RunReport): one
notification and at most one failure dialog instead of one per share.

The real UI runs with dialogs on; `run` and `which` are faked, so what
would reach notify-send and kdialog is recorded and nothing is shown.

SPDX-License-Identifier: GPL-3.0-or-later
"""

import io
import os
import subprocess
import tempfile
import unittest
from unittest import mock

import support

fsm = support.load_user_side()

ROOT = "/run/dolphin-fast-share-mount/1000"


class Desktop:
    """What the faked notify-send and kdialog were given."""

    def __init__(self, answers=()):
        self.calls = []
        self.answers = list(answers)  # return codes of kdialog --yesno, in order

    def run(self, argv, input_text=None, timeout=30, env=None):
        self.calls.append(list(argv))
        code = 0
        if "--yesno" in argv:
            code = self.answers.pop(0) if self.answers else 1
        return subprocess.CompletedProcess(argv, code, "", "")

    @property
    def notes(self):
        """(title, body, urgent) of each notification."""
        return [(argv[-2], argv[-1], "critical" in argv)
                for argv in self.calls if argv[0] == "notify-send"]

    @property
    def dialogs(self):
        return [argv[-1] for argv in self.calls if argv[0] == "kdialog" and "--error" in argv]


class RunReportCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        environment = {"HOME": self.tmp.name, "XDG_CONFIG_HOME": self.tmp.name,
                       "XDG_STATE_HOME": self.tmp.name, "XDG_RUNTIME_DIR": self.tmp.name}
        self.desktop = Desktop()
        self.programs = {"notify-send", "kdialog"}
        self.stderr = io.StringIO()
        patches = [
            mock.patch.dict(os.environ, environment),
            mock.patch.object(fsm.syslog, "syslog"),
            mock.patch.object(fsm.os, "getuid", return_value=1000),
            mock.patch.object(fsm, "tcp_probe", return_value=None),
            mock.patch.object(fsm, "find_helper", return_value=("/usr/libexec/helper", None)),
            mock.patch.object(fsm, "PasswordStore"),
            mock.patch.object(fsm, "resolve", return_value=set()),
            mock.patch.object(fsm, "path_responds", return_value=True),
            mock.patch.object(fsm, "server_display_name", return_value=None),
            mock.patch.object(fsm, "run", side_effect=lambda *a, **k: self.desktop.run(*a, **k)),
            mock.patch.object(fsm, "which", side_effect=lambda name: f"/usr/bin/{name}"
                              if name in self.programs else None),
            mock.patch("sys.stderr", self.stderr),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        fsm.PasswordStore.return_value.kind = None

    # -- mount --

    def mount_app(self, shares, outcomes, mounted=(), passwords=None, gui=True, host="nas",
                  open_mode="none"):
        """An App mounting SHARES on HOST. OUTCOMES: share -> helper results
        in order. MOUNTED: shares already mounted (no helper call).
        PASSWORDS: share -> answers in order (default: 'pw' each time)."""
        urls = [f"smb://{host}/{share}" for share in shares]
        args = fsm.build_parser().parse_args(["mount", *(["--gui"] if gui else []),
                                              "--user", "kris", *urls])
        app = fsm.App(args)
        app.uid = 1000
        app.config["open_mode"] = open_mode
        app.ui = fsm.UI(gui, app.log)
        answers = {share: list(values) for share, values in (passwords or {}).items()}
        self.prompted = []

        def ask_password(prompt):
            share = prompt.rsplit("(share ", 1)[1].rstrip("):")
            self.prompted.append(share)
            queue = answers.get(share)
            return queue.pop(0) if queue else "pw" if queue is None else None
        app.ui.ask_password = ask_password
        app.ui.ask_yes_no = lambda question: False
        entries = [fsm.MountEntry(f"{ROOT}/{host}/{share}@{host}", f"//{host}/{share}", "cifs",
                                  "rw,vers=3.1.1,username=kris") for share in mounted]
        mock.patch.object(fsm, "read_mounts", return_value=entries).start()
        self.addCleanup(mock.patch.stopall)
        queues = {share: list(results) for share, results in outcomes.items()}
        app.elevator = mock.Mock()

        def helper(path, args, password=None):
            result = queues[args[args.index("--share") + 1]].pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        app.elevator.run_helper.side_effect = helper
        return app

    @staticmethod
    def ok(share, host="nas"):
        return fsm.HelperResult(True, [["OK", f"{ROOT}/{host}/{share}@{host}", "3.1.1"]])

    @staticmethod
    def failure(code, message="x"):
        return fsm.HelperResult(False, [], code, message)


class SingleShareTests(RunReportCase):
    def test_one_share_mounted_notifies_as_before(self):
        self.programs -= {"dolphin", "xdg-open"}
        app = self.mount_app(["Photos"], {"Photos": [self.ok("Photos")]}, open_mode="tab")
        self.assertEqual(app.cmd_mount(), 0)
        self.assertEqual(self.desktop.notes, [
            ("Mounted", f"Mounted //nas/Photos at {ROOT}/nas/Photos@nas (SMB 3.1.1).", False),
            ("Mounted", f"Open {ROOT}/nas/Photos@nas in your file manager.", False),
        ])
        self.assertEqual(self.desktop.dialogs, [])

    def test_one_share_failed_shows_its_notification_and_dialog_at_once(self):
        app = self.mount_app(["Archive"], {"Archive": [self.failure("ENOSHARE")]})
        self.assertEqual(app.cmd_mount(), 1)
        body = "Share 'Archive' not found on nas (mount error 2)."
        self.assertEqual(self.desktop.notes, [("Share not found", body, True)])
        self.assertEqual(len(self.desktop.dialogs), 1)
        self.assertTrue(self.desktop.dialogs[0].startswith(f"Share not found\n\n{body}\n\nDetails:"))


class SeveralSharesTests(RunReportCase):
    MIXED = ["Photos", "Media", "Backups", "Music", "Scans", "Archive", "Projects"]

    def mixed_app(self, **options):
        return self.mount_app(
            self.MIXED,
            {"Photos": [self.ok("Photos")], "Backups": [self.failure("EAUTH", "Login failed")],
             "Music": [self.ok("Music")], "Archive": [self.failure("ENOSHARE")],
             "Projects": [self.ok("Projects")]},
            mounted=["Media"], passwords={"Backups": ["typo", None], "Scans": [None]}, **options)

    def test_mixed_outcomes_give_one_notification_and_one_dialog(self):
        app = self.mixed_app()
        self.assertEqual(app.cmd_mount(), 1)
        self.assertEqual(self.desktop.notes, [(
            "Mounted 4 of 7 shares",
            "Mounted: Photos, Music, Projects\n"
            "Already mounted: Media\n"
            "Cancelled: Scans\n"
            "Failed: Backups (Login failed), Archive (Share not found)",
            True)])
        self.assertEqual(len(self.desktop.dialogs), 1)
        dialog = self.desktop.dialogs[0]
        self.assertTrue(dialog.startswith(
            "2 of 7 shares could not be mounted\n\n"
            "Backups: Login failed for kris@nas: wrong user name or password.\n"
            "Archive: Share 'Archive' not found on nas (mount error 2).\n\nDetails: journalctl"),
            dialog)
        self.assertIn("\nLog: ", dialog)

    def test_the_log_keeps_every_outcome(self):
        app = self.mixed_app()
        app.cmd_mount()
        lines = self.stderr.getvalue().splitlines()
        self.assertIn("Cancelled: No password given for kris@nas.", lines)
        self.assertIn("Share not found: Share 'Archive' not found on nas (mount error 2).", lines)
        self.assertIn(f"Mounted: Mounted //nas/Projects at {ROOT}/nas/Projects@nas (SMB 3.1.1).",
                      lines)

    def test_all_mounted_is_one_quiet_notification(self):
        shares = ["Photos", "Media", "Music"]
        self.programs -= {"dolphin", "xdg-open"}
        app = self.mount_app(shares, {share: [self.ok(share)] for share in shares},
                             open_mode="tab")
        self.assertEqual(app.cmd_mount(), 0)
        self.assertEqual(self.desktop.notes, [(
            "Mounted 3 shares",
            f"Mounted: Photos, Media, Music\nOpen in your file manager: {ROOT}/nas", False)])
        self.assertEqual(self.desktop.dialogs, [])

    def test_all_failed_is_one_urgent_notification_and_one_dialog(self):
        shares = ["Photos", "Media", "Music"]
        app = self.mount_app(shares, {"Photos": [self.failure("ENOSHARE")],
                                      "Media": [self.failure("EHOST", "No route to host")],
                                      "Music": [self.failure("ETIMEOUT", "Took too long")]})
        self.assertEqual(app.cmd_mount(), 1)
        self.assertEqual(self.desktop.notes, [(
            "Mounted 0 of 3 shares",
            "Failed: Photos (Share not found), Media (Server not reachable), Music (Timed out)",
            True)])
        self.assertEqual(len(self.desktop.dialogs), 1)
        self.assertIn("Media: nas: No route to host.\nMusic: nas: Took too long.",
                      self.desktop.dialogs[0])

    def test_shares_on_several_servers_are_named_with_their_server(self):
        urls = ["smb://nas/Photos", "smb://files.example.org/Docs"]
        args = fsm.build_parser().parse_args(["mount", "--gui", "--no-open", "--user", "kris", *urls])
        app = fsm.App(args)
        app.uid = 1000
        app.ui = fsm.UI(True, app.log)
        app.ui.ask_password = lambda prompt: "pw"
        mock.patch.object(fsm, "read_mounts", return_value=[]).start()
        self.addCleanup(mock.patch.stopall)
        app.elevator = mock.Mock()
        app.elevator.run_helper.side_effect = [self.ok("Photos"), self.ok("Docs", "files.example.org")]
        self.assertEqual(app.cmd_mount(), 0)
        self.assertEqual(self.desktop.notes[0][1], "Mounted: nas/Photos, files.example.org/Docs")

    def test_run_stopping_failure_is_shown_once_and_the_summary_covers_the_rest(self):
        shares = ["Photos", "Media", "Music", "Scans"]
        dismissed = self.failure("EAUTHORIZE", "The request for administrator rights was dismissed")
        app = self.mount_app(shares, {"Photos": [self.ok("Photos")], "Media": [self.ok("Media")],
                                      "Music": [dismissed]})
        self.assertEqual(app.cmd_mount(), 1)
        self.assertEqual(app.elevator.run_helper.call_count, 3)
        self.assertEqual(self.desktop.notes, [
            ("Not authorised", "The request for administrator rights was dismissed.", True),
            ("Mounted 2 of 4 shares",
             "Mounted: Photos, Media\nFailed: Music (Not authorised)\nNot tried: Scans", True),
        ])
        self.assertEqual(len(self.desktop.dialogs), 1)
        self.assertTrue(self.desktop.dialogs[0].startswith("Not authorised\n\n"))


class BoundTests(RunReportCase):
    def run_shares(self, shares, outcome_of):
        """Mount SHARES; OUTCOME_OF(share) is 'mounted', 'already' or 'missing'."""
        mounted = [share for share in shares if outcome_of(share) == "already"]
        results = {share: [self.ok(share) if outcome_of(share) == "mounted"
                           else self.failure("ENOSHARE")]
                   for share in shares if outcome_of(share) != "already"}
        app = self.mount_app(shares, results, mounted=mounted)
        app.cmd_mount()
        self.assertEqual(len(self.desktop.notes), 1)
        return self.desktop.notes[0]

    def test_exactly_the_limit_lists_every_name(self):
        names = ["Photos", "Media", "Music", "Scans", "Archive", "Projects"]
        self.assertEqual(len(names), fsm.SUMMARY_NAMES)
        title, body, _ = self.run_shares(names, lambda share: "mounted")
        self.assertEqual(body, "Mounted: " + ", ".join(names))
        self.assertNotIn("more", body)

    def test_one_past_the_limit_says_one_more(self):
        names = ["Photos", "Media", "Music", "Scans", "Archive", "Projects", "Backups"]
        title, body, _ = self.run_shares(names, lambda share: "mounted")
        self.assertEqual(title, "Mounted 7 shares")
        self.assertEqual(body, "Mounted: Photos, Media, Music, Scans, Archive, Projects and 1 more")

    def test_far_past_the_limit_stays_bounded(self):
        # 40 shares, three outcomes in an irregular order: 22 mounted,
        # 10 already mounted, 8 not found.
        pattern = "mmamxmaammxmmammaxmmmaxmamxmmaxmmamaxmx"
        pattern += "m" * (40 - len(pattern))
        shares = [f"Share{word}" for word in (
            "Alpha Bravo Charlie Delta Echo Foxtrot Golf Hotel India Juliet Kilo Lima Mike "
            "November Oscar Papa Quebec Romeo Sierra Tango Uniform Victor Whiskey Xray Yankee "
            "Zulu Amber Birch Cedar Dune Ember Fern Grove Heath Iris Jade Kelp Larch Moss Nettle"
        ).split()]
        kinds = dict(zip(shares, ({"m": "mounted", "a": "already", "x": "missing"}[c]
                                  for c in pattern)))
        counts = {kind: sum(1 for k in kinds.values() if k == kind)
                  for kind in ("mounted", "already", "missing")}
        title, body, urgent = self.run_shares(shares, kinds.get)
        self.assertEqual(title, f"Mounted {counts['mounted'] + counts['already']} of 40 shares")
        lines = body.split("\n")
        self.assertTrue(lines[0].endswith(f" and {counts['mounted'] - fsm.SUMMARY_NAMES} more"))
        self.assertTrue(lines[1].endswith(f" and {counts['already'] - fsm.SUMMARY_NAMES} more"))
        self.assertTrue(lines[2].endswith(f" and {counts['missing'] - fsm.SUMMARY_NAMES} more"))
        self.assertTrue(urgent)
        self.assertLess(len(body), 700)
        dialog = self.desktop.dialogs[0]
        self.assertIn(f"\nand {counts['missing'] - fsm.SUMMARY_NAMES} more (all of them are in the log)",
                      dialog)
        self.assertEqual(dialog.split("\n\nDetails:")[0].count("not found"), fsm.SUMMARY_NAMES)

    def test_long_cause_is_cut_with_an_ellipsis(self):
        message = "The server sent something odd " + "and then more of it " * 20
        app = self.mount_app(["Photos", "Media", "Music"],
                             {"Photos": [self.ok("Photos")], "Media": [self.failure("EODD", message)],
                              "Music": [self.ok("Music")]})
        app.cmd_mount()
        line = self.desktop.dialogs[0].split("\n")[2]
        self.assertTrue(line.startswith("Media: The server sent something odd and then"), line)
        self.assertTrue(line.endswith("…"), line)
        self.assertEqual(len(line), len("Media: ") + fsm.SUMMARY_CAUSE_LIMIT)
        self.assertIn(message.strip(), self.stderr.getvalue())

    def test_long_names_are_cut_in_the_middle(self):
        long_name = "Quarterly_Reports_" * 5 + "Final"
        app = self.mount_app([long_name, "Media"], {long_name: [self.ok(long_name)],
                                                   "Media": [self.ok("Media")]})
        app.cmd_mount()
        shown = self.desktop.notes[0][1].split(": ", 1)[1].split(", ")[0]
        self.assertEqual(len(shown), fsm.SUMMARY_NAME_LIMIT)
        self.assertTrue(shown.startswith("Quarterly_") and shown.endswith("Final"), shown)


class UnmountTests(RunReportCase):
    def unmount_app(self, picked, results, answers=(), gui=True):
        args = fsm.build_parser().parse_args(["unmount", *(["--gui"] if gui else []), "--choose"])
        app = fsm.App(args)
        app.uid = 1000
        app.ui = fsm.UI(gui, app.log)
        self.desktop.answers = list(answers)
        names = ["Backups", "Media", "Music", "Photos", "Scans"]
        app.ui.choose_with_all = lambda text, items, verb, all_label: picked
        mock.patch.object(fsm, "read_mounts", return_value=[
            fsm.MountEntry(f"{ROOT}/nas/{name}@nas", f"//nas/{name}", "cifs", "rw")
            for name in names]).start()
        self.addCleanup(mock.patch.stopall)
        queues = {name: list(results[name]) for name in results}
        app.elevator = mock.Mock()
        app.elevator.run_helper.side_effect = \
            lambda helper, args, password=None: queues[args[args.index("--path") + 1]
                                                       .rsplit("/", 1)[1].split("@")[0]].pop(0)
        return app

    BUSY = fsm.HelperResult(False, [], "EBUSY", "The share is in use")

    def test_several_unmounts_give_one_notification(self):
        # picked in an irregular order: Music, Backups, Scans, Media, Photos
        app = self.unmount_app([2, 0, 4, 1, 3], {
            "Music": [fsm.HelperResult(True, [])],
            "Backups": [self.BUSY],  # the detach offer is declined
            "Scans": [self.BUSY, fsm.HelperResult(True, [])],  # detached
            "Media": [fsm.HelperResult(False, [], "ENOTMOUNTED", "Not mounted")],
            "Photos": [fsm.HelperResult(True, [])],
        }, answers=[1, 0])
        self.assertEqual(app.cmd_unmount(), 1)
        self.assertEqual(self.desktop.notes, [(
            "Unmounted 4 of 5 shares",
            "Unmounted: Music, Scans, Photos\n"
            "No longer mounted: Media\n"
            "Failed: Backups (Unmount failed)", True)])
        self.assertEqual(len(self.desktop.dialogs), 1)
        self.assertTrue(self.desktop.dialogs[0].startswith(
            "1 of 5 shares could not be unmounted\n\n"
            f"Backups: {ROOT}/nas/Backups@nas: The share is in use.\n"))
        questions = [argv for argv in self.desktop.calls if "--yesno" in argv]
        self.assertEqual(len(questions), 2, "the busy offer stays a question per share")

    def test_one_unmount_notifies_as_before(self):
        app = self.unmount_app([3], {"Photos": [fsm.HelperResult(True, [])]})
        self.assertEqual(app.cmd_unmount(), 0)
        self.assertEqual(self.desktop.notes, [
            ("Unmounted", f"//nas/Photos ({ROOT}/nas/Photos@nas).", False)])

    def test_several_files_in_one_share_are_one_share(self):
        args = fsm.build_parser().parse_args(
            ["unmount", "--gui", f"{ROOT}/nas/Media@nas/one.txt", f"{ROOT}/nas/Media@nas/sub/two.txt"])
        app = fsm.App(args)
        app.uid = 1000
        app.ui = fsm.UI(True, app.log)
        mock.patch.object(fsm, "read_mounts", return_value=[
            fsm.MountEntry(f"{ROOT}/nas/Media@nas", "//nas/Media", "cifs", "rw")]).start()
        self.addCleanup(mock.patch.stopall)
        app.elevator = mock.Mock()
        app.elevator.run_helper.return_value = fsm.HelperResult(True, [])
        self.assertEqual(app.cmd_unmount(), 0)
        self.assertEqual(self.desktop.notes, [
            ("Unmounted", f"//nas/Media ({ROOT}/nas/Media@nas).", False)])


class UnreportedEndTests(RunReportCase):
    """A share that ends without an outcome, or in an exception, is a failure."""

    def test_three_refused_user_names_fail_the_share(self):
        urls = ["smb://nas/Photos", "smb://nas/Media", "smb://nas/Music"]
        args = fsm.build_parser().parse_args(["mount", "--gui", "--no-open", *urls])
        app = fsm.App(args)
        app.uid = 1000
        app.ui = fsm.UI(True, app.log)
        answers = ["bad,name", ";jordan", "x=y", "jordan"]
        app.ui.can_ask = lambda: True
        app.ui.ask_user_name = lambda prompt, default: answers.pop(0)
        app.ui.ask_password = lambda prompt: "pw"
        mock.patch.object(fsm, "read_mounts", return_value=[]).start()
        self.addCleanup(mock.patch.stopall)
        app.elevator = mock.Mock()
        app.elevator.run_helper.side_effect = [self.ok("Media"), self.ok("Music")]
        self.assertEqual(app.cmd_mount(), 2)
        self.assertEqual(len(self.desktop.notes), 4, "three refusals shown as they came, one summary")
        self.assertEqual(self.desktop.notes[-1], (
            "Mounted 2 of 3 shares",
            "Mounted: Media, Music\nFailed: Photos (User name not supported)", True))
        self.assertEqual(len(self.desktop.dialogs), 4)
        self.assertTrue(self.desktop.dialogs[-1].startswith(
            "1 of 3 shares could not be mounted\n\nPhotos: User name not supported: x=y\n\n"),
            self.desktop.dialogs[-1])

    def test_a_failed_share_with_no_outcome_is_a_failure_not_untried(self):
        shares = ["Photos", "Media", "Music", "Scans"]
        app = self.mount_app(shares, {})

        def handled(ref):
            if ref.share == "Media":
                return 1  # ends without reporting anything
            if ref.share == "Music":
                app.report.add("failed", "Share not found", "Share 'Music' is gone.")
                return 1
            app.report.add("mounted", "Mounted", f"Mounted {ref.source}.")
            return 0
        app.mount_one = handled
        self.assertEqual(app.cmd_mount(), 1)
        self.assertEqual(self.desktop.notes, [(
            "Mounted 2 of 4 shares",
            "Mounted: Photos, Scans\nFailed: Media (Failed), Music (Share not found)", True)])
        self.assertIn("\n\nMedia: No cause was reported; the log has the details.\n"
                      "Music: Share 'Music' is gone.\n", self.desktop.dialogs[0])

    def test_an_exception_fails_the_share_in_progress(self):
        message = "helper exploded " + "with a very long explanation " * 6
        app = self.mount_app(["Photos", "Media", "Music"], {
            "Photos": [self.ok("Photos")], "Media": [RuntimeError(message)],
            "Music": [self.ok("Music")]})
        with self.assertRaises(RuntimeError):
            app.cmd_mount()
        self.assertEqual(self.desktop.notes, [(
            "Mounted 1 of 3 shares",
            "Mounted: Photos\nFailed: Media (Unexpected error)\nNot tried: Music", True)])
        line = self.desktop.dialogs[0].split("\n")[2]
        self.assertTrue(line.startswith("Media: RuntimeError: helper exploded with"), line)
        self.assertEqual(len(line), len("Media: ") + fsm.SUMMARY_CAUSE_LIMIT)
        self.assertTrue(line.endswith("…"))


class UnmountStopTests(RunReportCase):
    unmount_app = UnmountTests.unmount_app
    DISMISSED = fsm.HelperResult(False, [], "EAUTHORIZE", "The request was dismissed")

    def test_stop_during_unmount_by_choice_leaves_the_rest_untried(self):
        app = self.unmount_app([2, 0, 4, 3], {
            "Music": [fsm.HelperResult(True, [])], "Backups": [self.DISMISSED],
            "Scans": [fsm.HelperResult(True, [])], "Photos": [fsm.HelperResult(True, [])]})
        self.assertEqual(app.cmd_unmount(), 1)
        self.assertEqual(app.elevator.run_helper.call_count, 2)
        self.assertEqual(self.desktop.notes, [
            ("Unmount failed", f"{ROOT}/nas/Backups@nas: The request was dismissed.", True),
            ("Unmounted 1 of 4 shares",
             "Unmounted: Music\nFailed: Backups (Unmount failed)\nNot tried: Scans, Photos", True)])
        self.assertEqual(len(self.desktop.dialogs), 1, "the stop's own dialog only")

    def test_stop_during_unmount_by_targets_leaves_the_rest_untried(self):
        targets = [f"{ROOT}/nas/{name}@nas/{inside}" for name, inside in (
            ("Photos", "2024"), ("Backups", "old"), ("Scans", "receipts"), ("Photos", "2023"),
            ("Music", "live"))]
        args = fsm.build_parser().parse_args(["unmount", "--gui", *targets])
        app = fsm.App(args)
        app.uid = 1000
        app.ui = fsm.UI(True, app.log)
        mock.patch.object(fsm, "read_mounts", return_value=[
            fsm.MountEntry(f"{ROOT}/nas/{name}@nas", f"//nas/{name}", "cifs", "rw")
            for name in ("Backups", "Music", "Photos", "Scans")]).start()
        self.addCleanup(mock.patch.stopall)
        app.elevator = mock.Mock()
        app.elevator.run_helper.side_effect = [
            fsm.HelperResult(True, []),
            fsm.HelperResult(False, [], "EMISSING", "No way to get root rights")]
        self.assertEqual(app.cmd_unmount(), 1)
        self.assertEqual(app.elevator.run_helper.call_count, 2)
        self.assertEqual(self.desktop.notes[-1], (
            "Unmounted 1 of 4 shares",
            "Unmounted: Photos\nFailed: Backups (Unmount failed)\nNot tried: Scans, Music", True))
        self.assertEqual(len(self.desktop.notes), 2)

    def test_same_share_name_on_two_servers_is_named_with_its_server(self):
        args = fsm.build_parser().parse_args(["unmount", "--gui", "--choose"])
        app = fsm.App(args)
        app.uid = 1000
        app.ui = fsm.UI(True, app.log)
        app.ui.choose_with_all = lambda text, items, verb, all_label: [0, 1, 2]
        mock.patch.object(fsm, "read_mounts", return_value=[
            fsm.MountEntry(f"{ROOT}/files.example.org/Photos@files", "//files.example.org/Photos",
                           "cifs", "rw"),
            fsm.MountEntry(f"{ROOT}/nas/Media@nas", "//nas/Media", "cifs", "rw"),
            fsm.MountEntry(f"{ROOT}/nas/Photos@nas", "//nas/Photos", "cifs", "rw")]).start()
        self.addCleanup(mock.patch.stopall)
        app.elevator = mock.Mock()
        app.elevator.run_helper.return_value = fsm.HelperResult(True, [])
        self.assertEqual(app.cmd_unmount(), 0)
        self.assertEqual(self.desktop.notes, [(
            "Unmounted 3 shares",
            "Unmounted: files.example.org/Photos, nas/Media, nas/Photos", False)])


class TerminalTests(RunReportCase):
    def test_terminal_prints_every_line_as_before(self):
        app = self.mount_app(SeveralSharesTests.MIXED, {
            "Photos": [self.ok("Photos")], "Backups": [self.failure("EAUTH", "Login failed")],
            "Music": [self.ok("Music")], "Archive": [self.failure("ENOSHARE")],
            "Projects": [self.ok("Projects")]},
            mounted=["Media"], passwords={"Backups": ["typo", None], "Scans": [None]}, gui=False)
        self.assertEqual(app.cmd_mount(), 1)
        self.assertEqual(self.desktop.calls, [])
        self.assertEqual(self.stderr.getvalue().splitlines(), [
            f"Mounted: Mounted //nas/Photos at {ROOT}/nas/Photos@nas (SMB 3.1.1).",
            f"Already mounted: //nas/Media is already mounted at {ROOT}/nas/Media@nas.",
            "Login failed: Login failed for kris@nas: wrong user name or password.",
            f"Mounted: Mounted //nas/Music at {ROOT}/nas/Music@nas (SMB 3.1.1).",
            "Cancelled: No password given for kris@nas.",
            "Share not found: Share 'Archive' not found on nas (mount error 2).",
            f"Mounted: Mounted //nas/Projects at {ROOT}/nas/Projects@nas (SMB 3.1.1).",
        ])

    def test_terminal_unmount_prints_every_line_as_before(self):
        app = self.unmount_app_terminal()
        self.assertEqual(app.cmd_unmount(), 0)
        self.assertEqual(self.stderr.getvalue().splitlines(), [
            f"Not mounted: {ROOT}/nas/Media@nas is no longer mounted.",
            f"Unmounted: //nas/Photos ({ROOT}/nas/Photos@nas).",
            f"Unmounted: //nas/Backups ({ROOT}/nas/Backups@nas).",
        ])

    def unmount_app_terminal(self):
        return UnmountTests.unmount_app(self, [1, 3, 0], {
            "Media": [fsm.HelperResult(False, [], "ENOTMOUNTED", "Not mounted")],
            "Photos": [fsm.HelperResult(True, [])], "Backups": [fsm.HelperResult(True, [])]},
            gui=False)


if __name__ == "__main__":
    unittest.main()

# End of File #
