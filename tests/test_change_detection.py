"""Run the shared workflow's inline change detection against real git histories."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import yaml  # noqa: E402
from check_repository import Loader  # noqa: E402

WORKFLOW = yaml.load((ROOT / ".github/workflows/python-tests.yml").read_text(), Loader=Loader)
STEPS = WORKFLOW["jobs"]["test"]["steps"]
MANIFEST = "custom_components/example/manifest.json"
NAME = "current / Python 3.14 / ha / current"


def manifest(version="1.0.0", requirements=()):
    return json.dumps({"domain": "example", "version": version, "requirements": list(requirements)})


def job(identifier=1, conclusion="success", step="success", name=NAME):
    return {
        "id": identifier,
        "name": name,
        "conclusion": conclusion,
        "steps": [{"name": "Run tests", "conclusion": step}],
    }


class Detection(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "caller"
        self.root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "core.autocrlf", "false")
        self.git("remote", "add", "origin", self.root.as_uri())
        self.api = None
        self.summary = ""

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.root, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, files):
        for name, text in files.items():
            path = self.root / name
            if text is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "change")
        return self.git("rev-parse", "HEAD")

    def detect(
        self,
        changes,
        *,
        event="push",
        before=None,
        requirements=(),
        docs_args="",
        skip="true",
        forced="false",
        base_files=None,
    ):
        base = self.commit(
            {
                MANIFEST: manifest(requirements=requirements),
                "custom_components/example/sensor.py": "A = 1\n",
                **(base_files or {}),
            }
        )
        if event == "pull_request":
            self.git("checkout", "-q", "-b", "topic")
            self.commit(changes)
            self.git("checkout", "-q", "main")
            self.git("merge", "-q", "--no-ff", "-m", "merge", "topic")
        else:
            self.commit(changes)
        output = self.root.parent / "output"
        summary = self.root.parent / "summary"
        output.write_text("")
        summary.write_text("")
        step = next(s for s in STEPS if s.get("id") == "changes")
        script = step["run"].split("\n", 1)[1].rsplit("CHANGES", 1)[0]
        sha = self.git("rev-parse", "HEAD")
        environment = {
            "SKIP_NON_CODE": skip,
            "EVENT_NAME": event,
            "BEFORE": base if before is None else before,
            "FORCED": forced,
            "DOMAIN": "example",
            "TEST_PROFILE": "ha",
            "DOCS_PYTEST_ARGS": docs_args,
            "CHECK_RUN_ID": "1",
            "GH_TOKEN": "token",
            "GITHUB_API_URL": "https://api.invalid",
            "GITHUB_REPOSITORY": "owner/caller",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_SHA": sha,
            "GITHUB_RUN_ID": "10",
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(summary),
        }

        def urlopen(request, timeout):
            if self.api is None:
                raise OSError("HTTP Error 403")
            path = request.full_url.removeprefix("https://api.invalid/repos/owner/caller")
            return io.BytesIO(json.dumps(self.api(path, sha)).encode())

        original = Path.cwd()
        os.chdir(self.root)
        try:
            with (
                patch.dict(os.environ, environment),
                patch("builtins.print"),
                patch("urllib.request.urlopen", urlopen),
            ):
                exec(compile(script, "shared-workflow-changes", "exec"), {})
        finally:
            os.chdir(original)
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        result = values["run-tests"] == "true", values["doc-checks"] == "true"
        self.summary = summary.read_text()
        self.assertEqual(bool(self.summary), not result[0])
        return result

    def fresh(self, changes, **options):
        api = self.api
        self.setUp()
        self.api = api
        return self.detect(changes, **options)


class ChangeDetection(Detection):
    def test_documentation_only_skips_on_push_and_pull_request(self):
        for event in ("push", "pull_request"):
            with self.subTest(event=event):
                changes = {"README.md": "a", "docs/guide.md": "b", "docs/img/a.PNG": "c"}
                self.assertEqual(self.fresh(changes, event=event), (False, False))

    def test_code_and_non_documentation_files_run_everything(self):
        for name in (
            "custom_components/example/sensor.py",
            "custom_components/example/README.md",
            "tests/README.md",
            "docs/script.py",
            "docs/data.yaml",
            "requirements_test.txt",
            ".github/workflows/tests.yml",
            "hacs.json",
        ):
            for event in ("push", "pull_request"):
                with self.subTest(name=name, event=event):
                    changes = {name: "B = 2\n", "README.md": "a"}
                    self.assertEqual(self.fresh(changes, event=event), (True, False))

    def test_code_renamed_into_documentation_runs(self):
        changes = {"custom_components/example/sensor.py": None, "docs/sensor.md": "A = 1\n"}
        self.assertEqual(self.detect(changes), (True, False))

    def test_only_a_manifest_version_bump_skips_even_the_example_checks(self):
        changes = {MANIFEST: manifest("1.0.1", ["imagespec>=1"])}
        self.assertEqual(
            self.detect(changes, requirements=["imagespec>=1"], docs_args="tests/x.py"),
            (False, False),
        )
        self.assertEqual(self.fresh({MANIFEST: manifest("1.0.1", ["imagespec>=2"])}), (True, False))
        self.assertEqual(self.fresh({MANIFEST: '{"domain": "example"}'}), (True, False))

    def test_documentation_runs_the_available_example_checks(self):
        for options in (
            {"requirements": ["imagespec[x]>=1"]},
            {"docs_args": "tests/components/example/test_docs.py"},
            {"base_files": {"custom_components/example/draw.py": "from imagespec import render\n"}},
        ):
            with self.subTest(options=options):
                self.assertEqual(self.fresh({"docs/a.md": "a"}, **options), (False, True))

    def test_examples_need_a_check_that_covers_them(self):
        payload = {"examples/payload/a.yaml": "a"}
        other = {"examples/blueprints/a.yaml": "a"}
        imagespec = {"requirements": ["imagespec>=1"]}
        self.assertEqual(self.fresh(payload), (True, False))
        self.assertEqual(self.fresh(payload, **imagespec), (False, True))
        self.assertEqual(self.fresh(other, **imagespec), (True, False))
        self.assertEqual(self.fresh(other, docs_args="tests/x.py"), (False, True))
        marked = {"requirements": ['imagespec>=1; python_version >= "99"']}
        self.assertEqual(self.fresh(payload, **marked), (True, False))

    def test_uncertain_comparisons_run_everything(self):
        for options in (
            {"event": "workflow_dispatch"},
            {"event": "schedule"},
            {"before": ""},
            {"before": "0" * 40},
            {"before": "1" * 40},
            {"forced": "true"},
            {"skip": "false"},
        ):
            with self.subTest(options=options):
                self.assertEqual(self.fresh({"README.md": "a"}, **options), (True, False))
        self.assertEqual(self.fresh({}), (True, False))

    def test_test_steps_are_conditional_but_the_job_always_runs(self):
        self.assertNotIn("if", WORKFLOW["jobs"]["test"])
        self.assertNotIn("if", WORKFLOW["jobs"]["lint"])
        self.assertEqual(STEPS[0]["with"]["fetch-depth"], 2)
        self.assertEqual(STEPS[1]["id"], "changes")
        for step in STEPS[2:]:
            self.assertIn("if", step)
        self.assertEqual(STEPS[-1]["name"], "Run tests")
        self.assertEqual(STEPS[-1]["if"], "steps.changes.outputs.run-tests != 'false'")


class PullRequestProof(Detection):
    CODE = {"custom_components/example/sensor.py": "A = 2\n"}

    def github(self, *, pull=None, tree=None, run=None, previous=None, current=None):
        head = "b" * 40

        def respond(path, sha):
            if path.startswith(f"/commits/{sha}/pulls"):
                return [
                    {
                        "number": 7,
                        "merged_at": "2026-01-01T00:00:00Z",
                        "merge_commit_sha": sha,
                        "base": {"ref": "main", "repo": {"full_name": "owner/caller"}},
                        "head": {"sha": head},
                        **(pull or {}),
                    }
                ]
            if path == f"/git/commits/{head}":
                return {"tree": {"sha": tree or self.git("rev-parse", "HEAD^{tree}")}}
            if path == "/actions/runs/10":
                return {"workflow_id": 5}
            if path.startswith("/actions/workflows/5/runs?event=pull_request&head_sha=" + head):
                return {
                    "workflow_runs": [
                        {
                            "id": 9,
                            "head_sha": head,
                            "status": "completed",
                            "conclusion": "success",
                            "html_url": "https://example.invalid/9",
                            **(run or {}),
                        }
                    ]
                }
            run_id = path.split("/")[3]
            listed = {"10": current or [job()], "9": [job(2)] if previous is None else previous}
            return {"jobs": listed[run_id], "total_count": len(listed[run_id])}

        self.api = respond

    def test_same_tree_that_passed_on_the_pull_request_is_not_tested_again(self):
        self.github()
        self.assertEqual(self.detect(self.CODE), (False, False))
        self.assertIn("PR #7", self.summary)
        self.assertIn(self.git("rev-parse", "HEAD^{tree}"), self.summary)

    def test_anything_uncertain_runs_the_tests(self):
        for name, options in {
            "direct push": {"pull": {"merged_at": None}},
            "not the merge commit": {"pull": {"merge_commit_sha": "c" * 40}},
            "other base": {"pull": {"base": {"ref": "dev", "repo": {"full_name": "owner/caller"}}}},
            "tree differs": {"tree": "d" * 40},
            "failed run": {"run": {"conclusion": "failure"}},
            "unfinished run": {"run": {"status": "in_progress", "conclusion": None}},
            "missing combination": {"previous": [job(2, name="other")]},
            "failed combination": {"previous": [job(2, conclusion="failure")]},
            "skipped test step": {"previous": [job(2, step="skipped")]},
            "missing shard": {"current": [job(1), job(3)]},
            "own job unknown": {"current": [job(4)]},
        }.items():
            with self.subTest(name=name):
                self.github(**options)
                self.assertEqual(self.fresh(self.CODE), (True, False))

    def test_api_refusal_and_manual_runs_run_the_tests(self):
        self.assertEqual(self.detect(self.CODE), (True, False))
        self.github()
        for event in ("workflow_dispatch", "schedule"):
            with self.subTest(event=event):
                self.assertEqual(self.fresh(self.CODE, event=event), (True, False))


if __name__ == "__main__":
    unittest.main()
