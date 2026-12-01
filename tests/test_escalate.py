"""Tests for upstream sync escalation routing."""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "escalate.py"


class EscalationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.report_path = self.root / "report.json"
        self.log_path = self.root / "apply.log"
        self.log_path.write_text("updated: example\nFAILED example\nleft open: item\n")
        self.env = os.environ.copy()
        self.env.update(
            {
                "REPORT": str(self.report_path),
                "APPLY_LOG": str(self.log_path),
                "REPO": "codev-workshops/workshop-sync",
                "RUN_ID": "123",
                "RUN_URL": "https://github.com/codev-workshops/workshop-sync/actions/runs/123",
                "DRY_RUN": "1",
            }
        )

    def tearDown(self):
        self.temp.cleanup()

    def run_script(self):
        return subprocess.run(
            [sys.executable, str(SCRIPT)],
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )

    def write_report(self, report):
        self.report_path.write_text(json.dumps(report))

    def issue_blocks(self, output):
        return re.findall(
            r"DRY_RUN issue title: (.*?)\nDRY_RUN issue body:\n"
            r"(.*?)(?=\nDRY_RUN issue title:|\Z)",
            output,
            flags=re.DOTALL,
        )

    def test_missing_report_creates_failure_record_issue_only(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        blocks = self.issue_blocks(result.stdout)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0][0], "Upstream sync failed")
        self.assertNotIn("Upstream sync needs attention", result.stdout)
        self.assertIn("the sync run crashed before report.json was written", blocks[0][1])

    def test_seed_failure_and_unmapped_are_split_and_filtered(self):
        self.write_report(
            {
                "apply": {
                    "updated": [],
                    "pushed": [],
                    "merged": [],
                    "left_open": [],
                    "conflicts": [],
                    "no_snapshot": [],
                    "failed": [],
                    "seed_failed": [
                        "dbx-migration-plugin -> dbx-migration-plugin: error: failed to push "
                        "some refs to 'https://github.com:443/codev-workshops/dbx-migration-plugin'"
                    ],
                },
                "needs_attention": ["seed_failed", "unmapped"],
                "discover": {
                    "gone": [],
                    "unmapped": ["DWHMigrationDemo", "aws2-modules"],
                },
            }
        )
        result = self.run_script()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        blocks = self.issue_blocks(result.stdout)
        self.assertEqual(len(blocks), 2)
        failure_title, failure_body = blocks[0]
        attention_title, attention_body = blocks[1]
        self.assertEqual(failure_title, "Upstream sync failed")
        self.assertTrue(attention_title.startswith("Upstream sync needs attention ("))
        self.assertIn(
            "Failures in this run (seed_failed) are tracked in ", attention_body
        )
        self.assertIn(
            "they are not part of this issue — do not act on them.", attention_body
        )
        filtered_json = re.search(r"```json\n(.*?)\n```", attention_body, flags=re.DOTALL)
        self.assertIsNotNone(filtered_json)
        report = json.loads(filtered_json.group(1))
        self.assertEqual(report["needs_attention"], ["unmapped"])
        self.assertNotIn("failed", report["apply"])
        self.assertNotIn("seed_failed", report["apply"])
        log_tail = attention_body.split("<details><summary>apply.log</summary>", 1)[1]
        self.assertNotIn("FAILED", log_tail)

    def test_unmapped_only_creates_attention_issue(self):
        self.write_report({"needs_attention": ["unmapped"], "apply": {}, "discover": {}})
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        blocks = self.issue_blocks(result.stdout)
        self.assertEqual(len(blocks), 1)
        self.assertTrue(blocks[0][0].startswith("Upstream sync needs attention ("))

    def test_empty_attention_does_nothing(self):
        self.write_report({"needs_attention": [], "apply": {}, "discover": {}})
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), "nothing needs attention")

    def test_failed_only_creates_failure_record_issue(self):
        self.write_report(
            {
                "needs_attention": ["failed"],
                "apply": {"failed": ["one failed operation"], "seed_failed": []},
            }
        )
        result = self.run_script()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        blocks = self.issue_blocks(result.stdout)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0][0], "Upstream sync failed")
        self.assertIn("- one failed operation", blocks[0][1])

    def test_issue_creation_retries_without_label(self):
        gh_bin = self.root / "bin"
        gh_bin.mkdir()
        gh_stub = gh_bin / "gh"
        gh_stub.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "with open(os.environ['GH_CALLS'], 'a') as calls:\n"
            "    calls.write(' '.join(sys.argv[1:]) + '\\n')\n"
            "if '--label' in sys.argv:\n"
            "    sys.exit(1)\n"
            "print('https://github.com/codev-workshops/workshop-sync/issues/21')\n"
        )
        gh_stub.chmod(0o755)
        calls_path = self.root / "gh-calls.txt"
        self.write_report(
            {"needs_attention": ["failed"], "apply": {"failed": ["operation failed"]}}
        )
        self.env.update(
            {
                "DRY_RUN": "0",
                "GH_CALLS": str(calls_path),
                "PATH": f"{gh_bin}{os.pathsep}{self.env['PATH']}",
            }
        )
        result = self.run_script()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        gh_calls = [c for c in calls_path.read_text().splitlines() if c.startswith("issue create")]
        self.assertEqual(len(gh_calls), 2)
        self.assertIn("--label", gh_calls[0])
        self.assertNotIn("--label", gh_calls[1])

    def gh_stub(self, open_issues):
        gh_bin = self.root / "bin"
        gh_bin.mkdir()
        stub = gh_bin / "gh"
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "if '--body-file' in args:\n"
            "    i = args.index('--body-file') + 1\n"
            "    args[i] = open(args[i]).read()\n"
            "with open(os.environ['GH_CALLS'], 'a') as calls:\n"
            "    calls.write(json.dumps(args) + '\\n')\n"
            "if sys.argv[1:3] == ['issue', 'list']:\n"
            f"    print(json.dumps({open_issues!r}))\n"
            "elif sys.argv[1:3] == ['issue', 'create']:\n"
            "    print('https://github.com/codev-workshops/workshop-sync/issues/99')\n"
        )
        stub.chmod(0o755)
        calls_path = self.root / "gh-calls.txt"
        self.env.update({"DRY_RUN": "0", "GH_CALLS": str(calls_path),
                         "PATH": f"{gh_bin}{os.pathsep}{self.env['PATH']}"})
        return calls_path

    def gh_calls(self, calls_path):
        if not calls_path.exists():
            return []
        return [json.loads(c)[:2] + json.loads(c)[2:3] for c in calls_path.read_text().splitlines()]

    OPEN = [
        {"number": 31, "title": "Upstream sync failed (2026-11-15, run 2)", "url": "u31"},
        {"number": 29, "title": "Upstream sync failed (2026-11-01, run 1)", "url": "u29"},
        {"number": 30, "title": "Upstream sync needs attention", "url": "u30"},
    ]

    def test_failure_comments_on_oldest_open_issue_and_closes_duplicates(self):
        calls = self.gh_stub(self.OPEN)
        self.env["FAILURE_MENTION"] = "@owner"
        self.write_report({"needs_attention": ["failed"], "apply": {"failed": ["x: 403"]}})
        result = self.run_script()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        made = self.gh_calls(calls)
        self.assertIn(["issue", "comment", "29"], made)
        self.assertIn(["issue", "close", "31"], made)
        self.assertNotIn(["issue", "close", "30"], made)
        self.assertFalse(any(c[:2] == ["issue", "create"] for c in made))
        body = json.loads(calls.read_text().splitlines()[1])
        self.assertTrue(body[body.index("--body-file") + 1].startswith("@owner "))

    def test_clean_full_run_closes_open_failure_issues(self):
        calls = self.gh_stub(self.OPEN)
        self.write_report({"needs_attention": [], "apply": {}})
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        made = self.gh_calls(calls)
        self.assertIn(["issue", "close", "29"], made)
        self.assertIn(["issue", "close", "31"], made)
        self.assertNotIn(["issue", "close", "30"], made)

    def test_dispatched_dry_run_files_nothing(self):
        calls = self.gh_stub(self.OPEN)
        self.env["DRY_RUN_INPUT"] = "true"
        self.write_report({"needs_attention": ["failed", "gone"],
                           "discover": {"gone": ["x"]}, "apply": {"failed": ["y: 404"]}})
        result = self.run_script()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.gh_calls(calls), [])
        self.assertIn("DRY_RUN issue title: Upstream sync needs attention", result.stdout)

    def test_partial_run_never_closes_failure_issues(self):
        for env in ({"ONLY": "helios-pay"}, {"DRY_RUN_INPUT": "true"}):
            with self.subTest(env=env):
                calls = self.root / "gh-calls.txt"
                if not (self.root / "bin").exists():
                    calls = self.gh_stub(self.OPEN)
                calls.unlink(missing_ok=True)
                self.env.update(env)
                self.write_report({"needs_attention": [], "apply": {}})
                result = self.run_script()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse(any(c[1] == "close" for c in self.gh_calls(calls)))
                for key in env:
                    self.env.pop(key)


if __name__ == "__main__":
    unittest.main()
