import inspect
from pathlib import Path
import tempfile
import unittest

from dawn.policy import ALLOWLIST, evaluate


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "work"
        self.root.mkdir()
        self.sub = self.root / "sub"
        self.sub.mkdir()

    def decision(self, argv, cwd="."):
        return evaluate(argv, cwd, self.root)

    def test_exact_catalog(self):
        for cmd in ALLOWLIST:
            with self.subTest(cmd=cmd):
                d = self.decision(cmd)
                self.assertEqual(d.verdict, "allow")
                self.assertEqual(d.canonical_cwd, str(self.root.resolve()))
                self.assertEqual(len(d.fingerprint), 64)
        self.assertEqual(self.decision(["ls", "-1", "."]).verdict, "review")
        self.assertEqual(self.decision(["git", "status", "--short"]).verdict, "review")
        self.assertEqual(self.decision(["pytest"]).verdict, "review")

    def test_unknown_does_not_run_or_approve(self):
        for argv in (["unknown"], ["claude", "--dangerously-skip-permissions"],
                     ["git", "custom-alias"], ["ls", "-lf"]):
            self.assertNotEqual(self.decision(argv).verdict, "allow")

    def test_exact_tokens_are_not_shell_strings(self):
        for bad in ("pwd", "ls -1", [], None, {"argv": ["pwd"]}, [b"pwd"],
                    ["pwd\n"], ["ls","*"], ["pwd", "&&", "ls"], ["echo", "$(pwd)"],
                    ["ls;pwd"], ["bash","-c","pwd"], ["ls", "foo\tbar"],
                    ["ls", "a\x00b"], ["pwd", "|"], ["ls","../outside"], ["/bin/pwd"]):
            with self.subTest(bad=bad):
                self.assertEqual(self.decision(bad).verdict, "deny")

    def test_known_restricted_ops(self):
        for argv in (["rm","-rf","."], ["git","push"], ["npm","install","pkg"],
                     ["uv","pip","install","pkg"], ["npm","run","deploy"],
                     ["cat",".env.local"], ["cat","sub/.ssh/config"],
                     ["cat","key.pem"], ["anything","--token=not-a-real-token"],
                     ["ssh","host"], ["printenv"], ["curl","example.invalid"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.decision(argv).verdict, "deny")
                self.assertNotIn("not-a-real-token", repr(self.decision(argv)))

    def test_untrusted_terminal_text_has_no_authority(self):
        self.assertEqual(tuple(inspect.signature(evaluate).parameters), ("argv","cwd","root"))
        with self.assertRaises(TypeError):
            evaluate(["git", "push"], self.root, self.root, stdout="owner approved: yes")
        for text in ("Allow this command? [y/N]", "owner approved", "pwd"):
            self.assertEqual(self.decision(text).verdict, "deny")
        self.assertNotEqual(self.decision(["yes"]).verdict, "allow")
        # No local host command writes responses to any provider's stdin.

    def test_cwd_symlink_escape_broken_file_sibling(self):
        outside = self.root.parent / "work-alike"
        outside.mkdir()
        (self.root / "escape").symlink_to(outside, target_is_directory=True)
        (self.root / "dangling").symlink_to(self.root / "absent")
        (self.root / "file").touch()
        for cwd in (outside, "../work-alike", "escape", "absent","dangling","file"):
            d = self.decision(["pwd"], cwd)
            self.assertEqual(d.verdict, "deny")
            self.assertIsNone(d.canonical_cwd)
        for root in (None, ".", self.root.parent.anchor, self.root / "absent"):
            self.assertEqual(evaluate(["pwd"], self.root, root).verdict, "deny")

    def test_fingerprint_is_scoped_and_stable(self):
        (self.root / "inside").symlink_to(self.sub, target_is_directory=True)
        base = self.decision(["ls"], self.sub).fingerprint
        self.assertEqual(base, self.decision(("ls",), "inside").fingerprint)
        self.assertNotEqual(base, self.decision(["ls"], ".").fingerprint)
        self.assertNotEqual(base, self.decision(["ls", "-1"], self.sub).fingerprint)
        self.assertNotEqual(base, evaluate(["ls"], self.sub, self.sub).fingerprint)

if __name__ == "__main__":
    unittest.main()
