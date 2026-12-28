"""Exercise the release step without GitHub or either registry."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().with_name("release_version.py")
POLICY = {"latest_major": "11", "alias_minors": {"10": "10.12", "11": "11.1"}}


class ReleaseVersionTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.output = self.root / "output"
        self.policy = self.root / "policy.json"
        gh = self.root / "gh"
        gh.write_text(
            """#!/bin/sh
set -eu
[ "$1" = api ]
[ "$2" = 'repos/sakiladb/rqlite/contents/.github/rqlite-release-policy.json?ref=master' ]
[ "$3" = '-H' ]
[ "$4" = 'Accept: application/vnd.github.raw' ]
touch gh-called
cat policy.json
""",
            encoding="utf-8",
        )
        gh.chmod(0o755)

    def run_version(self, tag, pinned, *, release=True, policy=json.dumps(POLICY), prefix=""):
        (self.root / "Dockerfile").write_text(
            f"{prefix}ARG RQLITE_VERSION={pinned}\nFROM rqlite/rqlite:${{RQLITE_VERSION}}\n",
            encoding="utf-8",
        )
        self.output.unlink(missing_ok=True)
        self.policy.unlink(missing_ok=True)
        (self.root / "gh-called").unlink(missing_ok=True)
        if policy is not None:
            self.policy.write_text(policy, encoding="utf-8")
        return subprocess.run(
            [sys.executable, SCRIPT],
            cwd=self.root,
            env={
                "PATH": f"{self.root}{os.pathsep}{os.defpath}",
                "DEFAULT_BRANCH": "master",
                "GITHUB_REPOSITORY": "sakiladb/rqlite",
                "GITHUB_OUTPUT": str(self.output),
                "IS_RELEASE": str(release).lower(),
                "REF_NAME": tag,
            },
            capture_output=True,
            text=True,
            timeout=5,
        )

    def assert_tags(self, result, *, version, minor="", major="", latest=False):
        self.assertEqual(result.returncode, 0, result.stderr)
        outputs = dict(line.split("=", 1) for line in self.output.read_text().splitlines())
        self.assertEqual(outputs, {
            "rqlite_version": version,
            "minor_tag": minor,
            "major_tag": major,
            "is_latest": str(latest).lower(),
        })

    def assert_blocked(self, result, error):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(error, result.stderr)
        self.assertFalse(self.output.exists())

    def test_newest_minor_of_newest_major(self):
        result = self.run_version("v10.11.0", "10.11.1", policy=json.dumps({
            "latest_major": "10", "alias_minors": {"10": "10.11"},
        }))
        self.assert_tags(result, version="10.11.1", minor="10.11", major="10", latest=True)

    def test_stale_minor_rerun_on_current_major(self):
        result = self.run_version("v11.0.0", "11.0.1")
        self.assert_tags(result, version="11.0.1", minor="11.0")

    def test_stale_minor_rerun_after_major_rollover(self):
        result = self.run_version("v10.11.0", "10.11.1")
        self.assert_tags(result, version="10.11.1", minor="10.11")

    def test_maintenance_release_on_eligible_minor_of_older_major(self):
        result = self.run_version("v10.12.2", "10.12.3")
        self.assert_tags(result, version="10.12.3", minor="10.12", major="10")

    def test_build_only_events_skip_policy(self):
        for ref_name in ("master", "22/merge", "v10.11.0"):
            with self.subTest(ref_name=ref_name):
                result = self.run_version(ref_name, "10.11.1", release=False, policy=None)
                self.assert_tags(result, version="10.11.1")
                self.assertFalse((self.root / "gh-called").exists())

    def test_noncanonical_tags_are_blocked_before_policy_lookup(self):
        for tag in ("v010.11.0", "v10.011.0", "v10.11.01", "v10.11.0-rc.1", "v10.11", "10.11.0"):
            with self.subTest(tag=tag):
                self.assert_blocked(self.run_version(tag, "10.11.1"), "invalid release tag")
                self.assertFalse((self.root / "gh-called").exists())

    def test_tag_must_match_the_pinned_minor(self):
        self.assert_blocked(self.run_version("v10.12.0", "10.11.1"), "Dockerfile pins 10.11.1")
        self.assertFalse((self.root / "gh-called").exists())

    def test_dockerfile_pin_must_be_unambiguous(self):
        for pinned in (
            "10.11.x",
            "10.11.1 RQLITE_VERSION=10.12.0",
            "10.11.1\nARG RQLITE_VERSION=10.12.0",
            "10.11.1\nARG OTHER=1 RQLITE_VERSION=10.12.0",
            "10.11.1\nARG OTHER=1\u00a0RQLITE_VERSION=10.12.0",
            "10.11.1\n\u00a0ARG\vRQLITE_VERSION=10.12.0",
            "10.11.1\nARG OTHER=1 " + "\\" + "\n  RQLITE_VERSION=10.12.0",
            "10.11.1\nARG OTHER=1 " + "\\" + "\n\n  RQLITE_VERSION=10.12.0",
            "10.11.1\n# A comment ending with " + "\\" + "\nARG RQLITE_VERSION=10.12.0",
        ):
            with self.subTest(pinned=pinned):
                self.assert_blocked(self.run_version("v10.11.0", pinned), "one canonical ARG")
                self.assertFalse((self.root / "gh-called").exists())

    def test_duplicate_pin_using_the_dockerfile_escape_directive(self):
        result = self.run_version(
            "v10.11.0",
            "10.11.1\nARG OTHER=1 `\n  RQLITE_VERSION=10.12.0",
            prefix="# syntax=docker/dockerfile:1.6\n# escape=`\n",
        )
        self.assert_blocked(result, "one canonical ARG")
        self.assertFalse((self.root / "gh-called").exists())

    def test_policy_read_failure(self):
        self.assert_blocked(self.run_version("v10.11.0", "10.11.1", policy=None), "non-zero exit")
        self.assertTrue((self.root / "gh-called").exists())

    def test_malformed_or_inconsistent_policy_is_blocked(self):
        cases = [
            ("{", "Expecting property name"),
            ('{"latest_major":"10","latest_major":"11","alias_minors":{}}', "duplicate release policy key"),
            ('{"latest_major":"10","alias_minors":{"10":"10.11","10":"10.12"}}', "duplicate release policy key"),
            ('{"latest_major":"10","alias_minors":{"10":"11.1"}}', "invalid release policy entry"),
            ('{"latest_major":"10","alias_minors":{"10":"10.01"}}', "invalid release policy entry"),
            ('{"latest_major":"12","alias_minors":{"10":"10.11"}}', "latest_major must be listed"),
            ('{"latest_major":"11","alias_minors":{"11":"11.1"}}', "rqlite major 10 is missing"),
        ]
        for policy, error in cases:
            with self.subTest(policy=policy):
                self.assert_blocked(self.run_version("v10.11.0", "10.11.1", policy=policy), error)


if __name__ == "__main__":
    unittest.main()
