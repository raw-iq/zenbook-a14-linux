#!/usr/bin/env python3
"""Unit tests for the release decision in .github/workflows/kernel.yml.

The kernel workflow publishes a release on main only when the tree hash of kernel/ differs from
the one the newest release records. The decision is the shell of the step "Compare kernel/ with
the newest release"; these tests take that step's script from the workflow file and run it with
bash, with stand-ins for gh and git. No test reaches the network.

Run: python3 -I setup/test_kernel_release.py -v
"""

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parent.parent / ".github/workflows/kernel.yml"
STEP = "Compare kernel/ with the newest release"
TREE = "1f" * 20
OTHER = "2e" * 20


def step_script(name):
    """The run: | block of the step with this name, dedented."""
    lines = WORKFLOW.read_text().splitlines()
    for index, line in enumerate(lines):
        if re.fullmatch(r"\s*- name: " + re.escape(name), line):
            break
    else:
        raise AssertionError(f"no step {name!r} in {WORKFLOW}")
    for start in range(index + 1, len(lines)):
        if lines[start].strip() == "run: |":
            break
        if lines[start].lstrip().startswith("- name:"):
            raise AssertionError(f"step {name!r} has no run: | block")
    body = []
    indent = None
    for line in lines[start + 1:]:
        if line.strip() and indent is None:
            indent = len(line) - len(line.lstrip())
        if line.strip() and len(line) - len(line.lstrip()) < indent:
            break
        body.append(line[indent:] if line.strip() else "")
    return "\n".join(body) + "\n"


class DecisionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kernel-release-test-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)])
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        git = self.bin / "git"
        git.write_text(f'#!/bin/sh\n[ "$*" = "rev-parse HEAD:kernel" ] && echo {TREE}\n')
        git.chmod(0o755)

    def decide(self, gh):
        """Run the step with a gh stand-in; return (exit code, outputs, summary, log)."""
        fake = self.bin / "gh"
        fake.write_text("#!/bin/sh\n" + gh)
        fake.chmod(0o755)
        output, summary = self.tmp / "output", self.tmp / "summary"
        output.write_text("")
        summary.write_text("")
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}",
                   GITHUB_REPOSITORY="example/repo", GITHUB_OUTPUT=str(output),
                   GITHUB_STEP_SUMMARY=str(summary), RUNNER_TEMP=str(self.tmp),
                   RELEASE="7.4.0-rc4-a14-main-9")
        result = subprocess.run(["bash", "-e", "-c", step_script(STEP)], env=env,
                                capture_output=True, text=True)
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        return result.returncode, outputs, summary.read_text(), result.stdout + result.stderr

    @staticmethod
    def release(body):
        text = "7.4.0-rc4-a14-main-5 " + body
        return f"cat <<'EOF'\n{text}\nEOF\n"

    def test_no_release_yet_publishes(self):
        code, outputs, summary, log = self.decide(
            'echo "gh: Not Found (HTTP 404)" >&2\nexit 1\n')
        self.assertEqual(code, 0, log)
        self.assertEqual(outputs, {"tree": TREE, "publish": "yes"})
        self.assertIn("Release 7.4.0-rc4-a14-main-9", summary)

    def test_same_tree_as_the_newest_release_publishes_nothing_and_says_so(self):
        code, outputs, summary, log = self.decide(self.release(
            f"Zenbook A14 kernel.\n\nkernel/ tree: {TREE}\ncommit: abc"))
        self.assertEqual(code, 0, log)
        self.assertEqual(outputs["publish"], "no")
        self.assertIn(f"No release: kernel/ (tree {TREE}) is unchanged since release "
                      "7.4.0-rc4-a14-main-5.", summary)

    def test_changed_tree_publishes(self):
        code, outputs, summary, log = self.decide(self.release(f"kernel/ tree: {OTHER}"))
        self.assertEqual(code, 0, log)
        self.assertEqual(outputs["publish"], "yes")
        self.assertIn(f"has {OTHER}", summary)

    def test_release_without_a_recorded_tree_publishes(self):
        code, outputs, summary, log = self.decide(self.release("no tree line here"))
        self.assertEqual(code, 0, log)
        self.assertEqual(outputs["publish"], "yes")
        self.assertIn("no recorded tree", summary)

    def test_other_api_error_fails_the_step(self):
        code, outputs, summary, log = self.decide(
            'echo "gh: Server Error (HTTP 502)" >&2\nexit 1\n')
        self.assertEqual(code, 1)
        self.assertIn("cannot read the newest release", log)
        self.assertNotIn("publish", outputs)

    def test_release_job_runs_on_main_only(self):
        text = WORKFLOW.read_text()
        job = text[text.index("\n  release:\n"):]
        self.assertIn("if: github.ref == 'refs/heads/main'", job.split("steps:")[0])
        self.assertIn("contents: write", job.split("steps:")[0])
        self.assertIn("SHA256SUMS", job)
        self.assertIn("glymur-asus-zenbook-a14-ux3407na.dtb", job)


if __name__ == "__main__":
    unittest.main(verbosity=2)
