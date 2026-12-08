"""Tests for the terminal prompts of bin/fast-share-mount: the question goes
to the controlling terminal (/dev/tty, as getpass does; stderr without one),
so redirecting stdout or stderr cannot hide it; the answer comes from stdin.
No test opens the real /dev/tty: UI._open_terminal is replaced.

SPDX-License-Identifier: GPL-3.0-or-later
"""

import io
import unittest
from unittest import mock

import test_user_name
from support import load_user_side

fsm = load_user_side()


class TerminalInput(io.StringIO):
    """Typed lines on a stdin that says it is a terminal."""

    def isatty(self):
        return True


class InterruptedInput(TerminalInput):
    """A terminal where the user presses Ctrl+C at the prompt."""

    def readline(self, *args):
        raise KeyboardInterrupt


def undecodable():
    return UnicodeDecodeError("utf-8", b"caf\xe9\n", 3, 4, "invalid continuation byte")


class ScriptedInput(TerminalInput):
    """A terminal whose lines are given one by one; an exception in the
    list is raised by that readline instead (bytes not valid in the locale's
    encoding raise UnicodeDecodeError)."""

    def __init__(self, lines):
        super().__init__()
        self.lines = list(lines)

    def readline(self, *args):
        line = self.lines.pop(0) if self.lines else ""
        if isinstance(line, BaseException):
            raise line
        return line


class Screen(io.StringIO):
    """The controlling terminal: keeps what was written across opens."""

    def close(self):
        pass


SHARES = [("//nas/Media on /run/media", True), ("//files/backups on /run/backups", False),
          ("//printer/scans on /run/scans", False)]

SHARE_LIST = ("Unmount which shares?\n  1* //nas/Media on /run/media\n"
              "  2  //files/backups on /run/backups\n"
              "  3  //printer/scans on /run/scans\n")
SHARE_PROMPT = "Numbers to unmount (Enter for the ones marked *, 'all' for all): "


class TerminalPromptTests(unittest.TestCase):
    def ask(self, typed, question, terminal=None):
        """Run QUESTION(ui) with TYPED (a string or an input object) on stdin;
        return (result, terminal, stdout, stderr). TERMINAL is what opening
        the terminal does (default: a Screen that records what it gets)."""
        stdin = typed if isinstance(typed, io.StringIO) else TerminalInput(typed)
        screen = Screen()
        opener = {"return_value": screen} if terminal is None else {"side_effect": terminal}
        ui = fsm.UI(False, mock.Mock())
        with mock.patch("sys.stdin", stdin), \
                mock.patch.object(fsm.UI, "_open_terminal", **opener), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            result = question(ui)
        return result, screen.getvalue(), out.getvalue(), err.getvalue()

    def name(self, typed, terminal=None):
        return self.ask(typed, lambda ui: ui.ask_user_name("User name for nas:", "morgan"), terminal)

    def yes_no(self, typed, terminal=None):
        return self.ask(typed, lambda ui: ui.ask_yes_no("Detach /run/media anyway?"), terminal)

    def shares(self, typed, terminal=None):
        return self.ask(typed, lambda ui: ui.choose_many("Unmount which shares?", SHARES), terminal)

    def test_user_name(self):
        for typed, expected in (("riley\n", "riley"), ("\n", "morgan"), ("  CORP\\avery \t\n", "CORP\\avery"),
                                ("jordan", "jordan"), ("quinn\nextra\n", "quinn"), ("   \n", "morgan")):
            result, screen, out, err = self.name(typed)
            self.assertEqual(result, expected, repr(typed))
            self.assertEqual((out, err), ("", ""), repr(typed))
            self.assertEqual(screen, "User name for nas: [morgan] ", repr(typed))

    def test_user_name_without_a_default_shows_no_brackets(self):
        ui = fsm.UI(False, mock.Mock())
        for typed, expected in (("\n", ""), (" riley\n", "riley"), ("Casey.Lee", "Casey.Lee")):
            screen = Screen()
            with mock.patch("sys.stdin", TerminalInput(typed)), \
                    mock.patch.object(fsm.UI, "_open_terminal", return_value=screen):
                self.assertEqual(ui.ask_user_name("User name for nas:", ""), expected)
            self.assertEqual(screen.getvalue(), "User name for nas: ")

    def test_yes_no(self):
        for typed, expected in (("y\n", True), ("YES\n", True), ("  yes \n", True), ("\n", False),
                                ("no\n", False), ("yep\n", False), ("Y", True)):
            result, screen, out, err = self.yes_no(typed)
            self.assertIs(result, expected, repr(typed))
            self.assertEqual((out, err), ("", ""), repr(typed))
            self.assertEqual(screen, "Detach /run/media anyway? [y/N] ", repr(typed))

    def test_share_choice(self):
        for typed, expected in (("\n", [0]), (" all \n", [0, 1, 2]), ("3, 1\n", [2, 0]),
                                ("2 2 3", [1, 2]), ("4\n", None), ("two\n", None)):
            result, screen, out, err = self.shares(typed)
            self.assertEqual(result, expected, repr(typed))
            self.assertEqual(out, "", repr(typed))
            # The list is shown where its prompt is, never in a file.
            self.assertEqual(screen, SHARE_LIST + SHARE_PROMPT, repr(typed))
            bad = typed.strip()
            self.assertEqual(err, f"Not a number from the list: {bad}\n" if expected is None else "", repr(typed))

    def test_without_a_terminal_to_open_the_prompt_goes_to_stderr(self):
        failures = (OSError(6, "No such device or address"), PermissionError(13, "Permission denied"),
                    FileNotFoundError(2, "No such file or directory"))
        for failure in failures:
            result, screen, out, err = self.name("riley\n", terminal=failure)
            self.assertEqual((result, screen, out, err), ("riley", "", "", "User name for nas: [morgan] "))
            result, screen, out, err = self.yes_no("y\n", terminal=failure)
            self.assertEqual((result, screen, out, err), (True, "", "", "Detach /run/media anyway? [y/N] "))
            result, screen, out, err = self.shares("2\n", terminal=failure)
            self.assertEqual((result, screen, out, err), ([1], "", "", SHARE_LIST + SHARE_PROMPT))

    def test_a_terminal_that_fails_on_write_falls_back_to_stderr(self):
        class BrokenScreen(Screen):
            def write(self, text):
                raise OSError(5, "Input/output error")

        result, screen, out, err = self.name("avery\n", terminal=lambda: BrokenScreen())
        self.assertEqual((result, out, err), ("avery", "", "User name for nas: [morgan] "))

    def test_the_terminal_is_dev_tty(self):
        with mock.patch("builtins.open") as opened:
            fsm.UI._open_terminal()
        self.assertEqual(opened.call_args.args[:2], ("/dev/tty", "w"))

    def test_end_of_input_cancels(self):
        for ask, cancelled in ((self.name, None), (self.yes_no, False), (self.shares, None)):
            result, screen, out, err = ask("")
            self.assertIs(result, cancelled)
            self.assertEqual((out, err), ("", ""))
            # The next message starts on a line of its own.
            self.assertTrue(screen.endswith(" \n"), repr(screen))

    def test_ctrl_c_cancels_the_name_and_share_choice(self):
        for ask in (self.name, self.shares):
            result, screen, out, err = ask(InterruptedInput())
            self.assertIsNone(result)
            self.assertEqual((out, err), ("", ""))
            self.assertTrue(screen.endswith(" \n"), repr(screen))

    def test_ctrl_c_at_yes_no_aborts(self):
        with self.assertRaises(KeyboardInterrupt):
            self.yes_no(InterruptedInput())

    def test_undecodable_input_is_a_refused_answer(self):
        result, screen, out, err = self.name(ScriptedInput([undecodable()]))
        self.assertEqual((result, out, err), ("�", "", ""))
        self.assertFalse(fsm.is_valid_user(result))
        result, screen, out, err = self.yes_no(ScriptedInput([undecodable(), "y\n"]))
        self.assertEqual((result, out, err), (False, "", ""))
        result, screen, out, err = self.shares(ScriptedInput([undecodable(), "\n"]))
        self.assertEqual((result, out), (None, ""))
        self.assertEqual(err, "Not a number from the list: �\n")
        self.assertEqual(screen, SHARE_LIST + SHARE_PROMPT)

    def test_no_terminal_asks_nothing(self):
        piped = io.StringIO("riley\n")
        result, screen, out, err = self.ask(piped, lambda ui: ui.ask_user_name("User name for nas:", "morgan"))
        self.assertEqual((result, screen, out, err), (None, "", "", ""))
        result, screen, out, err = self.ask(piped, lambda ui: ui.ask_yes_no("Detach?"))
        self.assertEqual((result, screen, out, err), (False, "", "", ""))
        self.assertEqual(piped.read(), "riley\n")


class TerminalPasswordUI(fsm.UI):
    """The real terminal UI, with the password already typed."""

    def __init__(self):
        super().__init__(False, mock.Mock())

    def ask_password(self, prompt):
        return "opensesame"


class TerminalFlowTests(unittest.TestCase):
    """fast-share-mount mount in a terminal, from main()."""

    setUp = test_user_name.UserNameFlowTests.setUp

    def run_main(self, typed, urls, helper_results=()):
        """(exit code, the App, terminal text, stderr text)."""
        real_app, made = fsm.App, []

        def build(args):
            app = real_app(args)
            app.uid = 1000
            app.ui = TerminalPasswordUI()
            app.elevator = mock.Mock()
            app.elevator.run_helper.side_effect = list(helper_results)
            app.launch_folders = mock.Mock()
            made.append(app)
            return app

        screen = Screen()
        with mock.patch.object(fsm, "App", build), \
                mock.patch.object(fsm, "read_mounts", return_value=[]), \
                mock.patch.object(fsm.UI, "_open_terminal", return_value=screen), \
                mock.patch("sys.stdin", typed), \
                mock.patch("sys.stdout", new_callable=io.StringIO), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            code = fsm.main(["mount", "--no-open", *urls])
        return code, made[0], screen.getvalue(), err.getvalue()

    def test_ctrl_c_at_the_remember_question_exits_130_without_mounting(self):
        # Ctrl+C at "Remember the password ...?" ends the command, as before.
        code, app, screen, err = self.run_main(InterruptedInput(), ["smb://jordan@nas.example.net/Media"])
        self.assertEqual(code, 130)
        self.assertIn("Remember the password for jordan@nas.example.net", screen)
        self.assertNotIn("Remember the password", err)
        app.elevator.run_helper.assert_not_called()

    def test_undecodable_input_is_refused_and_the_run_goes_on(self):
        typed = ScriptedInput([undecodable(), "bad,name\n", undecodable(),  # the first server's three boxes
                               "Riley.Ng\n", undecodable()])  # the second server's box, then "Remember?"
        code, app, screen, err = self.run_main(
            typed, ["smb://nas.example.net/Media", "smb://files.example.org/Docs"],
            helper_results=[fsm.HelperResult(True, [["OK", "/run/dolphin-fast-share-mount/1000/files/Docs",
                                                     "3.1.1"]])])
        self.assertEqual(code, 2)
        self.assertNotIn("Unexpected error", err)
        self.assertEqual([line for line in err.splitlines() if line.startswith("Cannot mount")],
                         ["Cannot mount this location: User name not supported: �",
                          "Cannot mount this location: User name not supported: bad,name",
                          "Cannot mount this location: User name not supported: �"])
        self.assertEqual(screen.count("User name for nas.example.net (share Media): [morgan] "), 3)
        self.assertIn("Remember the password for Riley.Ng@files.example.org", screen)
        self.assertEqual(app.elevator.run_helper.call_count, 1)
        helper_args = app.elevator.run_helper.call_args.args[1]
        self.assertEqual(helper_args[helper_args.index("--host") + 1], "files.example.org")
        self.assertEqual(helper_args[helper_args.index("--user") + 1], "Riley.Ng")
        fsm.PasswordStore.return_value.put.assert_not_called()


if __name__ == "__main__":
    unittest.main()

# End of File #
