"""Tests for asking the user name when neither --user nor the address gives one.

SPDX-License-Identifier: GPL-3.0-or-later
"""

import io
import os
import subprocess
import tempfile
import unittest
from unittest import mock

import support
from test_user_side import FakeUI

fsm = support.load_user_side()

MOUNTED = "/run/dolphin-fast-share-mount/1000/nas.example.net/Media"


class NameUI(FakeUI):
    """FakeUI with a user name box: NAMES are the answers, None cancels.
    GUI is UI.gui (dialogs), set apart from --gui: App turns dialogs on from
    the environment too, and a run without --gui then asks no name."""

    def __init__(self, names=(), passwords=(), yes=False, can_ask=True, gui=False):
        super().__init__(passwords, yes)
        self.names = list(names)
        self.name_prompts, self.questions = [], []
        self.able = can_ask
        self.gui = gui

    def can_ask(self):
        return self.able

    def ask_user_name(self, prompt, default):
        self.name_prompts.append((prompt, default))
        return self.names.pop(0) if self.names else None

    def ask_yes_no(self, question):
        self.questions.append(question)
        return self.yes


class UserNameFlowTests(unittest.TestCase):
    """App.mount_one and cmd_mount with the system around them replaced."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        environment = {"HOME": self.tmp.name, "XDG_CONFIG_HOME": self.tmp.name,
                       "XDG_STATE_HOME": self.tmp.name, "XDG_RUNTIME_DIR": self.tmp.name}
        patches = [
            mock.patch.dict(os.environ, environment),
            mock.patch.object(fsm.syslog, "syslog"),
            mock.patch.object(fsm.os, "getuid", return_value=1000),
            mock.patch.object(fsm.getpass, "getuser", return_value="morgan"),
            mock.patch.object(fsm, "tcp_probe", return_value=None),
            mock.patch.object(fsm, "find_helper", return_value=("/usr/libexec/helper", None)),
            mock.patch.object(fsm, "PasswordStore"),
            mock.patch.object(fsm, "resolve", return_value=set()),
            mock.patch.object(fsm, "path_responds", return_value=True),
            mock.patch.object(fsm, "server_display_name", return_value=None),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.saved = {}
        store = fsm.PasswordStore.return_value
        store.kind = "kwallet"
        store.get.side_effect = self.saved.get
        store.put.return_value = True

    def app(self, ui, urls=("smb://nas.example.net/Media",), options=(), mounts=(),
            helper_results=()):
        args = fsm.build_parser().parse_args(["mount", "--no-open", *options, *urls])
        app = fsm.App(args)
        app.uid = 1000
        app.ui = ui
        app.config["user"] = None
        mock.patch.object(fsm, "read_mounts", return_value=list(mounts)).start()
        self.addCleanup(mock.patch.stopall)
        app.elevator = mock.Mock()
        app.elevator.run_helper.side_effect = list(helper_results)
        return app

    @staticmethod
    def ok(path=MOUNTED):
        return fsm.HelperResult(True, [["OK", path, "3.1.1"]])

    @staticmethod
    def denied():
        return fsm.HelperResult(False, [], "EAUTH", "Login failed")

    def logins(self, app):
        """(login arguments, password) of each helper call."""
        calls = []
        for call in app.elevator.run_helper.call_args_list:
            args, password = call.args[1], call.args[2]
            login = ["--guest"] if "--guest" in args else args[args.index("--user"):args.index("--user") + 2]
            calls.append((login, password))
        return calls

    @staticmethod
    def domains(app):
        """The --domain value (None without one) of each helper call."""
        found = []
        for call in app.elevator.run_helper.call_args_list:
            args = call.args[1]
            found.append(args[args.index("--domain") + 1] if "--domain" in args else None)
        return found

    def mount(self, app, url="smb://nas.example.net/Media"):
        return app.mount_one(fsm.parse_smb_url(url))

    def test_no_name_asks_with_the_login_name_as_default(self):
        ui = NameUI(names=["jordan"], passwords=["opensesame"])
        app = self.app(ui, helper_results=[self.ok()])
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(ui.name_prompts, [("User name for nas.example.net (share Media):", "morgan")])
        self.assertEqual(ui.prompts, ["Password for jordan@nas.example.net (share Media):"])
        self.assertEqual(self.logins(app), [(["--user", "jordan"], "opensesame")])

    def test_settings_user_is_the_default(self):
        ui = NameUI(names=["avery"], passwords=["opensesame"])
        app = self.app(ui, helper_results=[self.ok()])
        app.config["user"] = "avery"
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(ui.name_prompts[0][1], "avery")
        self.assertEqual(self.logins(app), [(["--user", "avery"], "opensesame")])

    def test_in_a_terminal_user_option_and_address_user_skip_the_box(self):
        for options, url, expected in (((("--user", "riley")), "smb://nas.example.net/Media", "riley"),
                                       ((), "smb://jordan@nas.example.net/Media", "jordan"),
                                       (("--user", "riley"), "smb://jordan@files.example.org/Docs", "riley")):
            ui = NameUI(passwords=["opensesame"])
            app = self.app(ui, urls=[url], options=options, helper_results=[self.ok()])
            self.assertEqual(self.mount(app, url), 0)
            self.assertEqual(ui.name_prompts, [])
            self.assertEqual(self.logins(app), [(["--user", expected], "opensesame")])

    def test_guest_option_skips_the_box(self):
        ui = NameUI()
        app = self.app(ui, options=["--guest"], helper_results=[self.ok()])
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(ui.name_prompts, [])
        self.assertEqual(self.logins(app), [(["--guest"], None)])

    def test_cancel_stops_like_a_cancelled_password(self):
        ui = NameUI(names=[None], passwords=["opensesame"])
        app = self.app(ui)
        self.assertEqual(self.mount(app), 1)
        self.assertEqual(ui.notes, [("Cancelled", "No user name given for nas.example.net.")])
        self.assertEqual(ui.prompts, [])
        app.elevator.run_helper.assert_not_called()

    def test_no_way_to_ask_uses_the_default(self):
        ui = NameUI(passwords=["opensesame"], can_ask=False)
        app = self.app(ui, helper_results=[self.ok()])
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(ui.name_prompts, [])
        self.assertEqual(self.logins(app), [(["--user", "morgan"], "opensesame")])

    def test_no_way_to_ask_with_an_unsupported_default_is_an_error(self):
        ui = NameUI(can_ask=False)
        app = self.app(ui)
        with mock.patch.object(fsm.getpass, "getuser", return_value="bad,name"):
            self.assertEqual(self.mount(app), 2)
        self.assertEqual(ui.errors, [("Cannot mount this location", "User name not supported: bad,name")])
        app.elevator.run_helper.assert_not_called()

    def test_no_way_to_ask_takes_the_default_as_a_plain_name(self):
        # Refused there as when nothing is asked (no terminal, no --gui).
        for setting in ("CORP\\jordan", "Lab-East;riley", "ad.example.org\\Avery Lee"):
            for options in (("--gui",), ()):
                ui = NameUI(names=["unused"], passwords=["opensesame"], can_ask=False)
                app = self.app(ui, options=options, helper_results=[self.ok()])
                app.config["user"] = setting
                self.assertEqual(self.mount(app), 2, (setting, options))
                self.assertEqual(ui.errors, [("Cannot mount this location", f"User name not supported: {setting}")])
                self.assertEqual(ui.name_prompts, [])
                app.elevator.run_helper.assert_not_called()
        ui = NameUI(passwords=["unused"], can_ask=False)
        app = self.app(ui, options=["--gui"], helper_results=[self.ok()])
        app.config["user"] = "GUEST"
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(self.logins(app), [(["--guest"], None)])

    def test_unsupported_login_name_is_not_the_default_of_the_box(self):
        for login, typed in (("bad,name", "riley"), ("--geometry", "avery"), ("-x", "Casey.Lee"),
                             ("CORP\\", "jordan")):
            ui = NameUI(names=[typed], passwords=["opensesame"])
            app = self.app(ui, helper_results=[self.ok()])
            with mock.patch.object(fsm.getpass, "getuser", return_value=login):
                self.assertEqual(self.mount(app), 0)
            self.assertEqual(ui.name_prompts, [("User name for nas.example.net (share Media):", "")])
            self.assertEqual(ui.errors, [])
            self.assertEqual(self.logins(app), [(["--user", typed], "opensesame")])

    def test_unsupported_default_never_reaches_the_dialog_argv(self):
        ref = fsm.parse_smb_url("smb://nas.example.net/Media")
        for login in ("--geometry", "-x", "bad,name"):
            for tool in ("kdialog", "zenity"):
                with mock.patch.object(fsm, "which", lambda name: f"/usr/bin/{name}" if name == tool else None), \
                        mock.patch.object(fsm, "run", return_value=subprocess.CompletedProcess(
                            [], 0, "riley\n", "")) as run:
                    app = self.app(fsm.UI(True, mock.Mock()))
                    self.assertEqual(app.choose_user(ref, login), ("riley", None, 0))
                argv = run.call_args.args[0]
                self.assertEqual(argv[-1], "", (login, tool))
                self.assertNotIn(login, argv)
            terminal = io.StringIO("\nriley\n")
            terminal.isatty = lambda: True
            app = self.app(fsm.UI(False, mock.Mock()))
            with mock.patch("sys.stdin", terminal), \
                    mock.patch.object(fsm.UI, "_to_terminal") as shown, \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as errors:
                self.assertEqual(app.choose_user(ref, login), ("riley", None, 0))
            self.assertEqual(shown.call_args_list, [mock.call("User name for nas.example.net (share Media): ")] * 2)
            self.assertEqual(errors.getvalue(), "Cannot mount this location: No user name given.\n")

    def test_supported_settings_name_with_a_domain_is_the_default_of_the_box(self):
        for setting in ("CORP\\jordan", "Lab-East;riley", "Guest"):
            ui = NameUI(names=["avery"], passwords=["opensesame"])
            app = self.app(ui, helper_results=[self.ok()])
            app.config["user"] = setting
            self.assertEqual(self.mount(app), 0)
            self.assertEqual([default for _, default in ui.name_prompts], [setting])

    def test_unsupported_name_is_asked_again(self):
        ui = NameUI(names=["jordan smith!", "", "riley"], passwords=["opensesame"])
        app = self.app(ui, helper_results=[self.ok()])
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(len(ui.name_prompts), 3)
        self.assertEqual([body for _, body in ui.errors],
                         ["User name not supported: jordan smith!", "No user name given."])
        self.assertEqual(self.logins(app), [(["--user", "riley"], "opensesame")])

    def test_three_unsupported_names_give_up(self):
        ui = NameUI(names=["-dash", "comma,name", "x" * 70, "riley"], passwords=["opensesame"])
        app = self.app(ui)
        self.assertEqual(self.mount(app), 2)
        self.assertEqual(len(ui.name_prompts), 3)
        self.assertEqual(len(ui.errors), 3)
        app.elevator.run_helper.assert_not_called()

    def test_typing_guest_mounts_as_guest(self):
        ui = NameUI(names=["GuEsT"], passwords=["opensesame"])
        app = self.app(ui, helper_results=[self.ok()])
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(ui.prompts, [])
        self.assertEqual(self.logins(app), [(["--guest"], None)])

    def test_saved_password_of_the_entered_name_is_used(self):
        self.saved.update({"morgan@nas.example.net": "wrongone", "riley@nas.example.net": "rileysecret",
                           "riley@files.example.org": "elsewhere"})
        ui = NameUI(names=["riley"])
        app = self.app(ui, helper_results=[self.ok()])
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(ui.prompts, [])
        self.assertEqual(self.logins(app), [(["--user", "riley"], "rileysecret")])
        fsm.PasswordStore.return_value.put.assert_not_called()

    def test_retry_with_a_changed_name(self):
        ui = NameUI(names=["morgan", "riley"], passwords=["first", "second"], yes=True)
        app = self.app(ui, helper_results=[self.denied(), self.ok()])
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(ui.name_prompts[1], ("Login failed as 'morgan'. User name for nas.example.net "
                                              "(share Media):", "morgan"))
        self.assertEqual(ui.prompts, ["Password for morgan@nas.example.net (share Media):",
                                      "Password for riley@nas.example.net (share Media):"])
        self.assertEqual(self.logins(app), [(["--user", "morgan"], "first"), (["--user", "riley"], "second")])
        self.assertEqual([q.split()[4] for q in ui.questions],
                         ["morgan@nas.example.net", "riley@nas.example.net"])
        fsm.PasswordStore.return_value.put.assert_called_once_with("riley@nas.example.net", "second")
        self.assertEqual(ui.errors, [])

    def test_retry_with_the_same_name_asks_the_password_again(self):
        ui = NameUI(names=["jordan", "jordan"], passwords=["typo", "right"], yes=True)
        app = self.app(ui, helper_results=[self.denied(), self.ok()])
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(ui.prompts[1], "Wrong password. Password for jordan@nas.example.net (share Media):")
        self.assertEqual(len(ui.questions), 1)
        fsm.PasswordStore.return_value.put.assert_called_once_with("jordan@nas.example.net", "right")

    def test_retry_to_a_name_with_a_saved_password_asks_no_password(self):
        self.saved["avery@nas.example.net"] = "averysecret"
        ui = NameUI(names=["jordan", "avery"], passwords=["typo"], yes=True)
        app = self.app(ui, helper_results=[self.denied(), self.ok()])
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(len(ui.prompts), 1)
        self.assertEqual(self.logins(app), [(["--user", "jordan"], "typo"), (["--user", "avery"], "averysecret")])
        fsm.PasswordStore.return_value.put.assert_not_called()

    def test_cancelled_name_on_retry_reports_the_failed_login(self):
        ui = NameUI(names=["jordan", None], passwords=["typo", "unused"])
        app = self.app(ui, helper_results=[self.denied()])
        self.assertEqual(self.mount(app), 1)
        self.assertEqual(app.elevator.run_helper.call_count, 1)
        self.assertEqual(ui.errors[0][0], "Login failed")
        self.assertIn("jordan@nas.example.net", ui.errors[0][1])

    def test_three_attempts_in_total(self):
        ui = NameUI(names=["jordan", "riley", "avery", "morgan"], passwords=["one", "two", "three", "four"])
        app = self.app(ui, helper_results=[self.denied()] * 3)
        self.assertEqual(self.mount(app), 1)
        self.assertEqual(self.logins(app), [(["--user", "jordan"], "one"), (["--user", "riley"], "two"),
                                            (["--user", "avery"], "three")])
        self.assertEqual(len(ui.name_prompts), 3)

    def test_explicit_name_retries_ask_only_the_password(self):
        ui = NameUI(names=["unused"], passwords=["typo", "right"])
        app = self.app(ui, options=["--user", "riley"], helper_results=[self.denied(), self.ok()])
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(ui.name_prompts, [])
        self.assertEqual(self.logins(app), [(["--user", "riley"], "typo"), (["--user", "riley"], "right")])

    def test_one_question_per_server_in_a_run(self):
        urls = ["smb://nas.example.net/Media", "smb://files.example.org/Docs", "smb://nas.example.net/Backups",
                "smb://NAS.example.net/Photos"]
        ui = NameUI(names=["jordan", "avery"], passwords=["one", "two", "three", "four"])
        app = self.app(ui, urls=urls, helper_results=[self.ok()] * 4)
        app.launch_folders = mock.Mock()
        self.assertEqual(app.cmd_mount(), 0)
        self.assertEqual([default for _, default in ui.name_prompts], ["morgan", "morgan"])
        self.assertEqual([prompt.split()[3] for prompt, _ in ui.name_prompts],
                         ["nas.example.net", "files.example.org"])
        self.assertEqual([login for login, _ in self.logins(app)],
                         [["--user", "jordan"], ["--user", "avery"], ["--user", "jordan"], ["--user", "jordan"]])

    def test_name_corrected_on_a_retry_is_reused_for_the_next_share(self):
        urls = ["smb://nas.example.net/Media", "smb://nas.example.net/Backups", "smb://files.example.org/Docs"]
        ui = NameUI(names=["morgan", "riley", "avery"], passwords=["one", "two", "three", "four"])
        app = self.app(ui, urls=urls, helper_results=[self.denied(), self.ok(), self.ok(), self.ok()])
        app.launch_folders = mock.Mock()
        self.assertEqual(app.cmd_mount(), 0)
        self.assertEqual(len(ui.name_prompts), 3)
        self.assertEqual([login for login, _ in self.logins(app)],
                         [["--user", "morgan"], ["--user", "riley"], ["--user", "riley"], ["--user", "avery"]])

    def test_nothing_is_asked_before_an_existing_mount_or_an_unreachable_server(self):
        entry = fsm.MountEntry(MOUNTED, "//nas.example.net/Media", "cifs", "rw,vers=3.1.1,username=riley")
        ui = NameUI(names=["jordan"])
        app = self.app(ui, mounts=[entry])
        app.opened = []
        app.open_folder = app.opened.append
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(ui.name_prompts, [])
        self.assertEqual(ui.notes, [("Already mounted", f"//nas.example.net/Media is already mounted at "
                                                        f"{MOUNTED} (logged in as riley).")])
        ui = NameUI(names=["jordan"])
        app = self.app(ui)
        with mock.patch.object(fsm, "tcp_probe", return_value="connection refused on port 445"):
            self.assertEqual(self.mount(app), 1)
        self.assertEqual(ui.name_prompts, [])
        with mock.patch.object(fsm, "find_helper", return_value=(None, "the helper is not installed")):
            self.assertEqual(self.mount(app), 1)
        self.assertEqual(ui.name_prompts, [])

    def test_explicit_name_keeps_the_unmount_hint(self):
        entry = fsm.MountEntry(MOUNTED, "//nas.example.net/Media", "cifs", "rw,vers=3.1.1,username=riley")
        ui = NameUI()
        app = self.app(ui, options=["--user", "jordan"], mounts=[entry])
        app.open_folder = mock.Mock()
        self.assertEqual(self.mount(app), 0)
        self.assertIn("(logged in as riley; unmount it to log in as jordan)", ui.notes[0][1])

    # -- a domain typed in the name box --

    def test_typed_domain_in_both_forms(self):
        for typed, user, domain in (("CORP\\jordan", "jordan", "CORP"),
                                    ("Branch-Office;riley", "riley", "Branch-Office"),
                                    ("ad.example.org\\Avery Lee", "Avery Lee", "ad.example.org")):
            self.saved.clear()
            fsm.PasswordStore.return_value.put.reset_mock()
            ui = NameUI(names=[typed], passwords=["opensesame"], yes=True)
            app = self.app(ui, helper_results=[self.ok()])
            self.assertEqual(self.mount(app), 0)
            key = f"{domain};{user}@nas.example.net"
            self.assertEqual(self.logins(app), [(["--user", user], "opensesame")])
            self.assertEqual(self.domains(app), [domain])
            self.assertEqual(ui.prompts, [f"Password for {key} (share Media):"])
            self.assertEqual(ui.questions, [f"Remember the password for {key} in KWallet if the mount works?"])
            fsm.PasswordStore.return_value.put.assert_called_once_with(key, "opensesame")

    def test_user_at_domain_is_not_split(self):
        ui = NameUI(names=["jordan@corp.example.com"], passwords=["opensesame"])
        app = self.app(ui, helper_results=[self.ok()])
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(self.logins(app), [(["--user", "jordan@corp.example.com"], "opensesame")])
        self.assertEqual(self.domains(app), [None])
        self.assertEqual(ui.prompts, ["Password for jordan@corp.example.com@nas.example.net (share Media):"])

    def test_typed_domain_wins_over_the_setting_and_the_address(self):
        cases = (("smb://nas.example.net/Media", "CORP\\jordan", "jordan", "CORP"),
                 ("smb://nas.example.net/Media", "riley", "riley", "WORKGROUP"),
                 ("smb://HOMELAB;@files.example.org/Docs", "Lab-East;avery", "avery", "Lab-East"),
                 ("smb://HOMELAB;@files.example.org/Docs", "morgan", "morgan", "HOMELAB"))
        for url, typed, user, domain in cases:
            ui = NameUI(names=[typed], passwords=["opensesame"])
            app = self.app(ui, urls=[url], helper_results=[self.ok()])
            app.config["domain"] = "WORKGROUP"
            self.assertEqual(self.mount(app, url), 0)
            self.assertEqual(self.logins(app), [(["--user", user], "opensesame")])
            self.assertEqual(self.domains(app), [domain])
            self.assertIn(f"{domain};{user}@", ui.prompts[0])

    def test_saved_password_is_looked_up_under_the_typed_domain(self):
        self.saved.update({"riley@nas.example.net": "nodomain", "CORP;riley@nas.example.net": "corpsecret",
                           "LAB;riley@nas.example.net": "labsecret"})
        ui = NameUI(names=["CORP;riley"])
        app = self.app(ui, helper_results=[self.ok()])
        app.config["domain"] = "LAB"
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(ui.prompts, [])
        self.assertEqual(self.logins(app), [(["--user", "riley"], "corpsecret")])
        self.assertEqual(self.domains(app), ["CORP"])
        fsm.PasswordStore.return_value.put.assert_not_called()

    def test_typed_domain_is_reused_for_the_server_other_shares(self):
        urls = ["smb://nas.example.net/Media", "smb://files.example.org/Docs", "smb://nas.example.net/Backups"]
        ui = NameUI(names=["CORP\\jordan", "avery"], passwords=["one", "two", "three"])
        app = self.app(ui, urls=urls, helper_results=[self.ok()] * 3)
        app.launch_folders = mock.Mock()
        self.assertEqual(app.cmd_mount(), 0)
        self.assertEqual(len(ui.name_prompts), 2)
        self.assertEqual([login for login, _ in self.logins(app)],
                         [["--user", "jordan"], ["--user", "avery"], ["--user", "jordan"]])
        self.assertEqual(self.domains(app), ["CORP", None, "CORP"])
        self.assertEqual(ui.prompts[2], "Password for CORP;jordan@nas.example.net (share Backups):")

    def test_retry_box_shows_the_typed_domain(self):
        ui = NameUI(names=["CORP;jordan", "CORP\\jordan"], passwords=["typo", "right"], yes=True)
        app = self.app(ui, helper_results=[self.denied(), self.ok()])
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(ui.name_prompts[1], ("Login failed as 'CORP\\jordan'. User name for nas.example.net "
                                              "(share Media):", "CORP\\jordan"))
        self.assertEqual(ui.prompts[1], "Wrong password. Password for CORP;jordan@nas.example.net (share Media):")
        self.assertEqual(self.domains(app), ["CORP", "CORP"])
        self.assertEqual(len(ui.questions), 1)

    def test_same_name_with_another_domain_is_a_changed_login(self):
        self.saved["LAB;jordan@nas.example.net"] = "labsecret"
        ui = NameUI(names=["CORP\\jordan", "LAB\\jordan", "jordan"], passwords=["typo", "plain"], yes=True)
        app = self.app(ui, helper_results=[self.denied(), self.denied(), self.ok()])
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(self.logins(app), [(["--user", "jordan"], "typo"), (["--user", "jordan"], "labsecret"),
                                            (["--user", "jordan"], "plain")])
        self.assertEqual(self.domains(app), ["CORP", "LAB", None])
        self.assertEqual(ui.prompts, ["Password for CORP;jordan@nas.example.net (share Media):",
                                      "Password for jordan@nas.example.net (share Media):"])
        fsm.PasswordStore.return_value.put.assert_called_once_with("jordan@nas.example.net", "plain")

    def test_unsupported_domain_and_empty_user_are_asked_again(self):
        ui = NameUI(names=["-bad\\jordan", "CORP\\", "corp,x;riley", "CORP\\riley"], passwords=["opensesame"])
        app = self.app(ui, helper_results=[self.ok()])
        self.assertEqual(self.mount(app), 2)
        self.assertEqual([body for _, body in ui.errors],
                         ["Domain not supported: -bad", "No user name after the domain: CORP\\",
                          "Domain not supported: corp,x"])
        app.elevator.run_helper.assert_not_called()
        ui = NameUI(names=["CORP;", "Lab West\\avery", "Lab-West\\avery"], passwords=["opensesame"])
        app = self.app(ui, helper_results=[self.ok()])
        self.assertEqual(self.mount(app), 0)
        self.assertEqual([body for _, body in ui.errors],
                         ["No user name after the domain: CORP;", "Domain not supported: Lab West"])
        self.assertEqual(self.logins(app), [(["--user", "avery"], "opensesame")])
        self.assertEqual(self.domains(app), ["Lab-West"])

    def test_guest_with_a_domain_passes_the_domain_like_the_address(self):
        ui = NameUI(names=["CORP\\Guest"], passwords=["unused"])
        app = self.app(ui, helper_results=[self.ok()])
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(ui.prompts, [])
        self.assertEqual(self.logins(app), [(["--guest"], None)])
        self.assertEqual(self.domains(app), ["CORP"])
        url = "smb://CORP;guest@files.example.org/Docs"
        app = self.app(NameUI(), urls=[url], helper_results=[self.ok()])
        self.assertEqual(self.mount(app, url), 0)
        self.assertEqual(self.logins(app), [(["--guest"], None)])
        self.assertEqual(self.domains(app), ["CORP"])

    # -- fixes from the review --

    def test_login_failure_names_the_login_that_was_tried(self):
        ui = NameUI(names=["jordan", "CORP\\riley"], passwords=["typo", None])
        app = self.app(ui, helper_results=[self.denied()])
        self.assertEqual(self.mount(app), 1)
        self.assertEqual(app.elevator.run_helper.call_count, 1)
        self.assertEqual(ui.prompts[1], "Password for CORP;riley@nas.example.net (share Media):")
        self.assertEqual(ui.errors, [("Login failed", "Login failed for jordan@nas.example.net: "
                                                      "wrong user name or password.")])

    def test_cancelled_first_box_stands_for_the_server_other_shares(self):
        urls = ["smb://nas.example.net/Media", "smb://files.example.org/Docs", "smb://nas.example.net/Backups",
                "smb://NAS.example.net/Photos"]
        ui = NameUI(names=[None, "avery"], passwords=["one"])
        app = self.app(ui, urls=urls, helper_results=[self.ok()])
        app.launch_folders = mock.Mock()
        self.assertEqual(app.cmd_mount(), 1)
        self.assertEqual([prompt.split()[3] for prompt, _ in ui.name_prompts],
                         ["nas.example.net", "files.example.org"])
        self.assertEqual(self.logins(app), [(["--user", "avery"], "one")])
        self.assertEqual([note for note in ui.notes if note[0] == "Cancelled"],
                         [("Cancelled", "No user name given for nas.example.net.")])

    def test_cancel_on_a_retry_does_not_stand_for_other_shares(self):
        urls = ["smb://nas.example.net/Media", "smb://nas.example.net/Backups"]
        ui = NameUI(names=["jordan", None, "riley"], passwords=["typo", "right"])
        app = self.app(ui, urls=urls, helper_results=[self.denied(), self.ok()])
        app.launch_folders = mock.Mock()
        self.assertEqual(app.cmd_mount(), 1)
        self.assertEqual(len(ui.name_prompts), 3)
        self.assertEqual(self.logins(app), [(["--user", "jordan"], "typo"), (["--user", "riley"], "right")])

    def test_name_whose_login_failed_is_asked_again_for_the_next_share(self):
        urls = ["smb://nas.example.net/Media", "smb://files.example.org/Docs", "smb://nas.example.net/Backups"]
        ui = NameUI(names=["CORP\\jordan", "CORP\\jordan", "CORP\\jordan", "avery", "riley"],
                    passwords=["one", "two", "three", "four", "five"])
        app = self.app(ui, urls=urls, helper_results=[self.denied()] * 3 + [self.ok(), self.ok()])
        app.launch_folders = mock.Mock()
        self.assertEqual(app.cmd_mount(), 1)
        self.assertEqual([default for _, default in ui.name_prompts],
                         ["morgan", "CORP\\jordan", "CORP\\jordan", "morgan", "morgan"])
        self.assertEqual(self.logins(app)[3:], [(["--user", "avery"], "four"), (["--user", "riley"], "five")])
        self.assertEqual(self.domains(app), ["CORP", "CORP", "CORP", None, None])

    # -- a name in the address is used as given, from the menu as in a terminal --

    def test_address_name_is_used_as_given_from_the_menu_and_a_terminal(self):
        cases = (("smb://jordan@nas.example.net/Media", None, "jordan"),
                 ("smb://avery@files.example.org/Docs", "casey", "avery"),
                 ("smb://Morgan.Lee@backup.example.com/Archive", None, "Morgan.Lee"))
        for options in (("--gui",), ()):
            for url, setting, expected in cases:
                ui = NameUI(names=["unused"], passwords=["opensesame"])
                app = self.app(ui, urls=[url], options=options, helper_results=[self.ok()])
                app.config["user"] = setting
                self.assertEqual(self.mount(app, url), 0)
                self.assertEqual(ui.name_prompts, [])
                self.assertEqual(self.logins(app), [(["--user", expected], "opensesame")])

    def test_menu_address_without_a_name_asks_with_the_setting_or_login_name(self):
        cases = (("smb://nas.example.net/Media", None, "morgan", "jordan"),
                 ("smb://files.example.org/Docs", "casey", "casey", "casey"),
                 ("smb://backup.example.com/Archive", "Riley.Ng", "Riley.Ng", "avery"))
        for url, setting, prefill, typed in cases:
            ui = NameUI(names=[typed], passwords=["opensesame"])
            app = self.app(ui, urls=[url], options=["--gui"], helper_results=[self.ok()])
            app.config["user"] = setting
            self.assertEqual(self.mount(app, url), 0)
            self.assertEqual([default for _, default in ui.name_prompts], [prefill])
            self.assertEqual(self.logins(app), [(["--user", typed], "opensesame")])

    def test_menu_user_and_guest_options_skip_the_box(self):
        for options, url, expected in ((("--gui", "--user", "riley"), "smb://jordan@nas.example.net/Media",
                                        ["--user", "riley"]),
                                       (("--gui", "--guest"), "smb://avery@files.example.org/Docs", ["--guest"]),
                                       (("--gui", "--user", "casey"), "smb://backup.example.com/Archive",
                                        ["--user", "casey"])):
            ui = NameUI(names=["unused"], passwords=["opensesame"])
            app = self.app(ui, urls=[url], options=options, helper_results=[self.ok()])
            self.assertEqual(self.mount(app, url), 0)
            self.assertEqual(ui.name_prompts, [])
            self.assertEqual([login for login, _ in self.logins(app)], [expected])

    def test_address_domain_goes_with_its_name_from_the_menu_and_a_terminal(self):
        cases = (("smb://CORP;jordan@nas.example.net/Media", None, "jordan", "CORP"),
                 ("smb://Branch-Office;riley@files.example.org/Docs", "WORKGROUP", "riley", "Branch-Office"),
                 ("smb://LAB;avery@backup.example.com/Archive", "WORKGROUP", "avery", "LAB"),
                 ("smb://casey@backup.example.com/Archive", "WORKGROUP", "casey", "WORKGROUP"))
        for options in (("--gui",), ()):
            for url, setting, user, domain in cases:
                ui = NameUI(names=["unused"], passwords=["opensesame"])
                app = self.app(ui, urls=[url], options=options, helper_results=[self.ok()])
                app.config["domain"] = setting
                self.assertEqual(self.mount(app, url), 0)
                self.assertEqual(ui.name_prompts, [])
                self.assertEqual(self.logins(app), [(["--user", user], "opensesame")])
                self.assertEqual(self.domains(app), [domain])

    def test_menu_address_domain_without_a_name_is_the_fallback(self):
        cases = (("smb://HOMELAB;@files.example.org/Docs", "WORKGROUP", "morgan", "jordan", "HOMELAB"),
                 ("smb://HOMELAB;@files.example.org/Docs", None, "morgan", "Lab-East;riley", "Lab-East"),
                 ("smb://CORP;@nas.example.net/Media", "WORKGROUP", "morgan", "avery", "CORP"))
        for url, setting, prefill, typed, domain in cases:
            ui = NameUI(names=[typed], passwords=["opensesame"])
            app = self.app(ui, urls=[url], options=["--gui"], helper_results=[self.ok()])
            app.config["domain"] = setting
            self.assertEqual(self.mount(app, url), 0)
            self.assertEqual([default for _, default in ui.name_prompts], [prefill])
            self.assertEqual(self.domains(app), [domain])

    def test_address_guest_mounts_as_guest_from_the_menu_and_a_terminal(self):
        url = "smb://guest@printer-box.example.net/Scans"
        for options in (("--gui",), ()):
            ui = NameUI(names=["avery"], passwords=["unused"])
            app = self.app(ui, urls=[url], options=options, helper_results=[self.ok()])
            self.assertEqual(self.mount(app, url), 0)
            self.assertEqual(ui.name_prompts, [])
            self.assertEqual(ui.prompts, [])
            self.assertEqual(self.logins(app), [(["--guest"], None)])

    def test_menu_address_name_retries_ask_only_the_password(self):
        url = "smb://riley@files.example.org/Docs"
        for options in (("--gui",), ()):
            ui = NameUI(names=["unused", "unused"], passwords=["typo", "right"])
            app = self.app(ui, urls=[url], options=options, helper_results=[self.denied(), self.ok()])
            self.assertEqual(self.mount(app, url), 0)
            self.assertEqual(ui.name_prompts, [])
            self.assertEqual(ui.prompts, ["Password for riley@files.example.org (share Docs):",
                                          "Wrong password. Password for riley@files.example.org (share Docs):"])
            self.assertEqual(self.logins(app), [(["--user", "riley"], "typo"), (["--user", "riley"], "right")])

    def test_menu_address_name_keeps_the_unmount_hint(self):
        entry = fsm.MountEntry(MOUNTED, "//nas.example.net/Media", "cifs", "rw,vers=3.1.1,username=riley")
        url = "smb://jordan@nas.example.net/Media"
        for options in (("--gui",), ()):
            ui = NameUI(names=["unused"])
            app = self.app(ui, urls=[url], options=options, mounts=[entry])
            app.open_folder = mock.Mock()
            self.assertEqual(self.mount(app, url), 0)
            self.assertEqual(ui.name_prompts, [])
            self.assertIn("(logged in as riley; unmount it to log in as jordan)", ui.notes[0][1])

    def test_shares_picked_from_a_server_root_follow_the_same_rule(self):
        cases = ((("--gui",), "smb://jordan@nas.example.net/", ["unused"], "jordan", []),
                 ((), "smb://jordan@nas.example.net/", ["unused"], "jordan", []),
                 (("--gui",), "smb://nas.example.net/", ["riley"], "riley", ["morgan"]))
        for options, url, names, expected, defaults in cases:
            ui = NameUI(names=names, passwords=["one", "two", "three"])
            ui.choose_with_all = mock.Mock(return_value=[0, 2])
            app = self.app(ui, urls=[url], options=options, helper_results=[self.ok()] * 2)
            app.launch_folders = mock.Mock()
            with mock.patch.object(fsm, "list_shares", return_value=(["Media", "Backups", "Photos"], None)):
                self.assertEqual(app.cmd_mount(), 0)
            self.assertEqual([default for _, default in ui.name_prompts], defaults)
            self.assertEqual([login for login, _ in self.logins(app)], [["--user", expected]] * 2)

    def test_menu_unsupported_address_name_is_still_refused_early(self):
        url = "smb://bad%2Cname@nas.example.net/Media"
        ui = NameUI(names=["jordan"])
        app = self.app(ui, urls=[url], options=["--gui"])
        self.assertEqual(app.cmd_mount(), 2)
        self.assertEqual(ui.errors, [("Cannot mount this location", "User name not supported: bad,name")])
        self.assertEqual(ui.name_prompts, [])

    def test_log_says_where_the_name_came_from(self):
        cases = ((["--user", "riley"], "smb://nas.example.net/Media", True,
                  "user name 'riley' for 'nas.example.net' from the option --user"),
                 (["--guest"], "smb://files.example.org/Docs", True,
                  "user name 'guest' for 'files.example.org' from the option --guest"),
                 ([], "smb://CORP;jordan@nas.example.net/Media", True,
                  "user name 'jordan' for 'nas.example.net' from the address, domain 'CORP'"),
                 (["--gui"], "smb://jordan@backup.example.com/Archive", True,
                  "user name 'jordan' for 'backup.example.com' from the address"),
                 (["--gui"], "smb://LAB;casey@files.example.org/Docs", True,
                  "user name 'casey' for 'files.example.org' from the address, domain 'LAB'"),
                 (["--gui"], "smb://backup.example.com/Archive", True,
                  "user name 'avery' for 'backup.example.com' from the name box"),
                 # No terminal to ask in (stdin not a tty), and no --gui.
                 ([], "smb://nas.example.net/Media", False,
                  "user name 'morgan' for 'nas.example.net' from the settings or login name, "
                  "not started from the menu or a terminal"),
                 # From the menu with no dialog program to ask with.
                 (["--gui"], "smb://files.example.org/Docs", False,
                  "user name 'morgan' for 'files.example.org' from the default, with no way to ask"))
        for options, url, can_ask, expected in cases:
            ui = NameUI(names=["avery"], passwords=["hunter-two-secret"], can_ask=can_ask)
            app = self.app(ui, urls=[url], options=options, helper_results=[self.ok()])
            app.log = mock.Mock()
            self.assertEqual(self.mount(app, url), 0)
            lines = [call.args[0] for call in app.log.method_calls]
            self.assertEqual([line for line in lines if line.startswith("user name '")], [expected])
            self.assertFalse([line for line in lines if "hunter-two-secret" in line])

    # -- a retry in another letter case, and a guest typed in the box --

    def test_retry_with_the_same_login_in_another_case_is_not_a_changed_login(self):
        for first, again, user, domain in (("jordan", "JORDAN", "jordan", None),
                                           ("CORP\\riley", "corp\\Riley", "riley", "CORP"),
                                           ("Avery", "avery", "Avery", None)):
            ui = NameUI(names=[first, again], passwords=["typo", "right"], yes=True)
            app = self.app(ui, helper_results=[self.denied(), self.ok()])
            self.assertEqual(self.mount(app), 0)
            key = f"{domain};{user}@nas.example.net" if domain else f"{user}@nas.example.net"
            self.assertEqual(ui.prompts[1], f"Wrong password. Password for {key} (share Media):")
            self.assertEqual(self.logins(app), [(["--user", user], "typo"), (["--user", user], "right")])
            self.assertEqual(self.domains(app), [domain, domain])
            self.assertEqual(len(ui.questions), 1)

    def test_typed_guest_denied_gets_the_retry_box(self):
        ui = NameUI(names=["guest", "avery"], passwords=["averysecret"])
        app = self.app(ui, helper_results=[self.denied(), self.ok()])
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(ui.name_prompts[1][1], "guest")
        self.assertEqual(self.logins(app), [(["--guest"], None), (["--user", "avery"], "averysecret")])

    def test_typing_guest_again_on_the_retry_stops(self):
        for again in ("guest", "GUEST", "Guest"):
            ui = NameUI(names=["guest", again], passwords=["unused"])
            app = self.app(ui, helper_results=[self.denied(), self.ok(), self.ok()])
            self.assertEqual(self.mount(app), 1)
            self.assertEqual(self.logins(app), [(["--guest"], None)])
            self.assertEqual(ui.prompts, [])
            # A guest login names the server only.
            self.assertEqual(ui.errors, [("Login failed", "Login failed for nas.example.net: "
                                                          "wrong user name or password.")])

    def test_failed_explicit_name_keeps_the_name_typed_for_the_server(self):
        urls = ["smb://nas.example.net/Media", "smb://jordan@nas.example.net/Backups",
                "smb://files.example.org/Docs", "smb://NAS.example.net/Photos"]
        ui = NameUI(names=["avery", "riley", "unused"], passwords=["one", "two", "typo", None, "three", "four"])
        app = self.app(ui, urls=urls, helper_results=[self.ok(), self.denied(), self.denied(), self.ok(),
                                                      self.ok()])
        app.launch_folders = mock.Mock()
        self.assertEqual(app.cmd_mount(), 1)
        self.assertEqual([prompt.split()[3] for prompt, _ in ui.name_prompts],
                         ["nas.example.net", "files.example.org"])
        self.assertEqual(self.logins(app), [(["--user", "avery"], "one"), (["--user", "jordan"], "two"),
                                            (["--user", "jordan"], "typo"), (["--user", "riley"], "three"),
                                            (["--user", "avery"], "four")])

    # -- dialogs from the environment without --gui (a script, an autostart entry) --

    def test_environment_dialogs_without_gui_use_the_setting_without_a_box(self):
        for url, setting, expected in (("smb://nas.example.net/Media", "avery", "avery"),
                                       ("smb://files.example.org/Docs", "Casey.Lee", "Casey.Lee"),
                                       ("smb://backup.example.com/Archive", "riley", "riley")):
            ui = NameUI(names=["unused"], passwords=["opensesame"], gui=True)
            app = self.app(ui, urls=[url], helper_results=[self.ok()])
            app.config["user"] = setting
            self.assertEqual(self.mount(app, url), 0)
            self.assertEqual(ui.name_prompts, [])
            self.assertEqual(self.logins(app), [(["--user", expected], "opensesame")])

    def test_environment_dialogs_without_gui_use_the_login_name_without_a_box(self):
        ui = NameUI(names=["unused"], passwords=["opensesame"], gui=True)
        app = self.app(ui, urls=["smb://files.example.org/Docs"], helper_results=[self.ok()])
        app.config["domain"] = "WORKGROUP"
        self.assertEqual(self.mount(app, "smb://files.example.org/Docs"), 0)
        self.assertEqual(ui.name_prompts, [])
        self.assertEqual(self.logins(app), [(["--user", "morgan"], "opensesame")])
        self.assertEqual(self.domains(app), ["WORKGROUP"])

    def test_environment_dialogs_without_gui_use_the_address_name_as_given(self):
        for url, setting, user, domain in (("smb://jordan@nas.example.net/Media", "avery", "jordan", None),
                                           ("smb://CORP;riley@files.example.org/Docs", None, "riley", "CORP"),
                                           ("smb://Morgan.Lee@backup.example.com/Archive", "casey", "Morgan.Lee",
                                            None)):
            ui = NameUI(names=["unused"], passwords=["opensesame"], gui=True)
            app = self.app(ui, urls=[url], helper_results=[self.ok()])
            app.config["user"] = setting
            self.assertEqual(self.mount(app, url), 0)
            self.assertEqual(ui.name_prompts, [])
            self.assertEqual(self.logins(app), [(["--user", user], "opensesame")])
            self.assertEqual(self.domains(app), [domain])

    def test_environment_dialogs_without_gui_find_the_saved_password(self):
        self.saved.update({"morgan@nas.example.net": "wrongone", "avery@nas.example.net": "averysecret",
                           "avery@files.example.org": "elsewhere"})
        ui = NameUI(names=["unused"], gui=True)
        app = self.app(ui, helper_results=[self.ok()])
        app.config["user"] = "avery"
        self.assertEqual(self.mount(app), 0)
        self.assertEqual(ui.name_prompts, [])
        self.assertEqual(ui.prompts, [])
        self.assertEqual(self.logins(app), [(["--user", "avery"], "averysecret")])

    def test_environment_dialogs_without_gui_retry_asks_only_the_password(self):
        ui = NameUI(names=["unused", "unused"], passwords=["typo", "right"], gui=True)
        app = self.app(ui, urls=["smb://backup.example.com/Archive"],
                       helper_results=[self.denied(), self.ok()])
        app.config["user"] = "casey"
        self.assertEqual(self.mount(app, "smb://backup.example.com/Archive"), 0)
        self.assertEqual(ui.name_prompts, [])
        self.assertEqual(ui.prompts, ["Password for casey@backup.example.com (share Archive):",
                                      "Wrong password. Password for casey@backup.example.com (share Archive):"])
        self.assertEqual(self.logins(app), [(["--user", "casey"], "typo"), (["--user", "casey"], "right")])

    def test_environment_dialogs_without_gui_log_the_source(self):
        cases = (("smb://nas.example.net/Media", "avery",
                  "user name 'avery' for 'nas.example.net' from the settings or login name, "
                  "not started from the menu or a terminal"),
                 ("smb://files.example.org/Docs", None,
                  "user name 'morgan' for 'files.example.org' from the settings or login name, "
                  "not started from the menu or a terminal"),
                 ("smb://LAB;jordan@backup.example.com/Archive", "riley",
                  "user name 'jordan' for 'backup.example.com' from the address, domain 'LAB'"))
        for url, setting, expected in cases:
            ui = NameUI(names=["unused"], passwords=["opensesame"], gui=True)
            app = self.app(ui, urls=[url], helper_results=[self.ok()])
            app.config["user"] = setting
            app.log = mock.Mock()
            self.assertEqual(self.mount(app, url), 0)
            lines = [call.args[0] for call in app.log.method_calls]
            self.assertEqual([line for line in lines if line.startswith("user name '")], [expected])

    # -- an empty domain before the separator in the box --

    def test_empty_domain_before_the_separator_is_asked_again(self):
        cases = ((["\\riley", ";riley", "riley"], "riley", "WORKGROUP",
                  ["No domain before the '\\': \\riley", "No domain before the ';': ;riley"]),
                 ([";avery", "CORP;avery"], "avery", "CORP", ["No domain before the ';': ;avery"]),
                 (["\\Jordan.Lee", "Lab-East\\Jordan.Lee"], "Jordan.Lee", "Lab-East",
                  ["No domain before the '\\': \\Jordan.Lee"]))
        for names, user, domain, problems in cases:
            ui = NameUI(names=names, passwords=["opensesame"])
            app = self.app(ui, helper_results=[self.ok()])
            app.config["domain"] = "WORKGROUP"
            self.assertEqual(self.mount(app), 0)
            self.assertEqual(len(ui.name_prompts), len(names))
            self.assertEqual([body for _, body in ui.errors], problems)
            self.assertEqual(self.logins(app), [(["--user", user], "opensesame")])
            self.assertEqual(self.domains(app), [domain])

    def test_three_empty_domains_give_up(self):
        ui = NameUI(names=[";", "\\casey", ";casey", "casey"], passwords=["opensesame"])
        app = self.app(ui)
        self.assertEqual(self.mount(app), 2)
        self.assertEqual([body for _, body in ui.errors],
                         ["No domain before the ';': ;", "No domain before the '\\': \\casey",
                          "No domain before the ';': ;casey"])
        app.elevator.run_helper.assert_not_called()

    def test_address_with_an_empty_domain_keeps_its_reading(self):
        ref = fsm.parse_smb_url("smb://;riley@nas.example.net/Media")
        self.assertEqual((ref.domain, ref.user), (None, "riley"))


class UserNameBoxTests(unittest.TestCase):
    """UI.ask_user_name against the real command lines of kdialog and zenity."""

    def ui(self, tool, stdout, returncode=0):
        ui = fsm.UI(True, mock.Mock())
        mock.patch.object(fsm, "which", lambda name: f"/usr/bin/{name}" if name == tool else None).start()
        self.run = mock.patch.object(fsm, "run", return_value=subprocess.CompletedProcess(
            [], returncode, stdout, "")).start()
        self.addCleanup(mock.patch.stopall)
        return ui

    def test_kdialog_inputbox(self):
        ui = self.ui("kdialog", "  jordan \n")
        self.assertEqual(ui.ask_user_name("User name for nas:", "morgan"), "jordan")
        self.assertEqual(self.run.call_args.args[0],
                         ["kdialog", "--title", fsm.APP_NAME, "--inputbox", "User name for nas:", "morgan"])
        self.assertTrue(ui.can_ask())

    def test_zenity_entry(self):
        ui = self.ui("zenity", "riley\n")
        self.assertEqual(ui.ask_user_name("User name for files:", "avery"), "riley")
        self.assertEqual(self.run.call_args.args[0],
                         ["zenity", "--entry", "--title", fsm.APP_NAME, "--text", "User name for files:",
                          "--entry-text", "avery"])

    def test_cancel_and_no_dialog_program(self):
        self.assertIsNone(self.ui("kdialog", "", returncode=1).ask_user_name("x", "morgan"))
        ui = self.ui("neither", "")
        self.assertIsNone(ui.ask_user_name("x", "morgan"))
        self.assertFalse(ui.can_ask())
        self.run.assert_not_called()

    def test_terminal(self):
        ui = fsm.UI(False, mock.Mock())
        terminal = io.StringIO("\n riley \n")
        terminal.isatty = lambda: True
        with mock.patch("sys.stdin", terminal), \
                mock.patch.object(fsm.UI, "_to_terminal") as shown, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as errors:
            self.assertEqual(ui.ask_user_name("User name for nas:", "morgan"), "morgan")
            self.assertEqual(shown.call_args_list, [mock.call("User name for nas: [morgan] ")])
            self.assertEqual(errors.getvalue(), "")
            self.assertEqual(ui.ask_user_name("User name for nas:", "morgan"), "riley")
            self.assertIsNone(ui.ask_user_name("User name for nas:", "morgan"))
            self.assertTrue(ui.can_ask())
        with mock.patch.object(fsm.sys.stdin, "isatty", return_value=False):
            self.assertIsNone(ui.ask_user_name("User name for nas:", "morgan"))
            self.assertFalse(ui.can_ask())


if __name__ == "__main__":
    unittest.main()

# End of File #
