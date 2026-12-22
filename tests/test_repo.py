"""Checks on the repository itself: it must stay publishable and runnable on the oldest supported Python."""
import ast
import os
import re
import stat
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TEXT = {".py", ".sh", ".md", ".html", ".js", ".css", ".svg", ".yml", ".yaml", ".json", ".txt", ""}
SKIP = {".git", "__pycache__", "node_modules"}
# Addresses that may appear: this machine, "every interface", and the range reserved for documentation.
ADDRESS_OK = re.compile(r"127\.0\.0\.1|0\.0\.0\.0|192\.0\.2\.\d+")
ADDRESS = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
MAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}", re.I)
HOME_PATH = re.compile(r"(?:/home/|/Users/)[A-Za-z0-9_.-]+")


def files():
    try:
        listed = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=REPO, capture_output=True,
                                text=True, check=True).stdout.split("\n")
        paths = [REPO / name for name in listed if name]
    except (OSError, subprocess.CalledProcessError):
        paths = [p for p in REPO.rglob("*") if p.is_file()]
    return [p for p in paths if p.is_file() and not SKIP & set(p.relative_to(REPO).parts) and p.suffix in TEXT]


class Repository(unittest.TestCase):
    def test_no_private_addresses_paths_or_mail(self):
        """Examples use 127.0.0.1, HOST, and names like kitchen, garage, attic: never a real
        machine's address, a person's home folder or a mail address."""
        found = []
        for path in files():
            text = path.read_text(encoding="utf-8")
            for number, line in enumerate(text.splitlines(), 1):
                where = f"{path.relative_to(REPO)}:{number}"
                for address in ADDRESS.findall(line):
                    if not ADDRESS_OK.fullmatch(address):
                        found.append(f"{where}: address {address}")
                for mail in MAIL.findall(line):
                    if not mail.lower().endswith((".example", "@example.com", "@example.org")):
                        found.append(f"{where}: mail address {mail}")
                for home in HOME_PATH.findall(line):
                    found.append(f"{where}: home folder {home}")
        self.assertEqual(found, [])

    def test_python_files_parse_and_use_only_the_standard_library(self):
        allowed = set(getattr(sys, "stdlib_module_names", ())) | {"peerchat", "tests", "__future__"}
        for path in files():
            if path.suffix != ".py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            if not getattr(sys, "stdlib_module_names", None):
                continue   # Python 3.9 has no list of its own modules; newer versions check this
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    names = [node.module or ""]
                for name in names:
                    self.assertIn(name.split(".")[0], allowed, f"{path.relative_to(REPO)} imports {name}")

    @unittest.skipIf(os.name == "nt", "no executable bit on Windows")
    def test_scripts_are_executable(self):
        for name in ("setup.sh", "join.sh", "run_tests.sh", "peer.py"):
            self.assertTrue((REPO / name).stat().st_mode & stat.S_IXUSR, f"{name} is not executable")

    def test_client_and_server_agree_on_the_version(self):
        from peerchat import __version__
        self.assertIn(f'VERSION = "{__version__}"', (REPO / "peer.py").read_text(encoding="utf-8"))
