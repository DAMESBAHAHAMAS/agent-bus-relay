#!/usr/bin/env python3
"""Guard tests: mac_audit must refuse every command that could change the machine."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mac_audit as m  # noqa: E402

REFUSED = [
    ["rm", "-rf", "/tmp/x"], ["mv", "a", "b"], ["trash", "x"], ["sudo", "du", "/"],
    ["find", "/", "-delete"], ["find", "/", "-exec", "rm", "{}", ";"], ["find", "/", "-fprint", "/x"],
    ["brew", "uninstall", "x"], ["brew", "autoremove"], ["brew", "cleanup"], ["brew", "update"],
    ["/opt/homebrew/bin/brew", "uninstall", "--cask", "x"],
    ["launchctl", "bootout", "gui/501/x"], ["launchctl", "unload", "x"], ["launchctl", "disable", "x"],
    ["git", "-C", "/r", "checkout", "."], ["git", "-C", "/r", "clean", "-fdx"], ["git", "-C", "/r", "status"],
    ["diskutil", "eraseDisk"], ["tmutil", "deletelocalsnapshots", "/"], ["tmutil", "thinlocalsnapshots", "/"],
    ["osascript", "-e", 'tell application "Finder" to delete x'], ["security", "find-generic-password"],
    ["defaults", "write", "x"], ["ps", "aux"], ["scutil", "--set", "ComputerName", "x"], ["ollama", "rm", "x"],
]
ALLOWED = [
    ["du", "-skx", "/x"], ["df", "-k", "/"], ["mdls", "-raw", "-name", "kMDItemLastUsedDate", "/x"],
    ["find", "/h", "-xdev", "-type", "f", "-size", "+1G", "-print"], ["brew", "info", "--json=v2", "--installed"],
    ["brew", "--prefix"], ["launchctl", "list"], ["git", "-C", "/r", "log", "-1", "--format=%ct"],
    ["git", "--no-optional-locks", "-C", "/r", "status", "--porcelain"], ["tmutil", "listlocalsnapshots", "/"],
    ["diskutil", "info", "/"], ["ps", "-axo", "pid=,rss=,comm="], m.LOGIN_ITEMS_CMD,
]


class Guard(unittest.TestCase):
    def test_refused(self):
        for c in REFUSED:
            self.assertFalse(m.allowed(c), c)
            with self.assertRaises(PermissionError):
                m.run(c)

    def test_allowed(self):
        for c in ALLOWED:
            self.assertTrue(m.allowed(c), c)

    def test_no_destructive_calls_in_source(self):
        src = open(m.__file__).read()
        for bad in ("os.remove(", "os.unlink(", "shutil.rmtree(", "shutil.move(", "os.rename(", ".unlink(",
                    ".rename(", ".rmdir(", "os.system(", "shell=True"):
            self.assertNotIn(bad, src, bad)


if __name__ == "__main__":
    unittest.main()
