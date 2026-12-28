"""Verify the GitHub gate against the actual workflow script."""

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest


class WorkflowGate(unittest.TestCase):
    def test_gate_requires_the_selected_execution_path(self):
        import textwrap
        workflow = Path(__file__).resolve().parents[2] / ".github/workflows/jenkins-ci.yml"
        gate = textwrap.dedent(workflow.read_text().split("  gate:\n")[-1].split("        run: |\n")[-1])

        def accepts(external, hosted, internal, *, portable=None, result=None, mirror="", route="success",
                    images=None, base="skipped", derived="skipped"):
            jobs = {}
            jobs["route"] = {"result": route, "outputs": {"mirror": mirror}}
            jobs["external"] = {"result": result or hosted, "outputs": {
                "hosted": hosted, "portable": portable if portable is not None else hosted,
            }}
            jobs["test"] = {"result": internal}
            jobs["jenkins_monitor"] = {"result": internal}
            jobs["route"]["outputs"]["images"] = json.dumps(images or {"missing": [], "derived": []})
            jobs["verify_base"] = {"result": base}
            jobs["verify_derived"] = {"result": derived}
            result = subprocess.run([sys.executable, "-c", gate], capture_output=True,
                                    env=dict(os.environ, RESULTS=json.dumps(jobs),
                                             GITHUB_STEP_SUMMARY=os.devnull, EXTERNAL_PR=external,
                                             GITHUB_EVENT_NAME="push" if mirror else "pull_request"))
            self.assertFalse(result.stderr, result.stderr)
            return result.returncode == 0

        images = {"missing": ["base", "axvisor-lvz"], "derived": ["axvisor-lvz"]}
        for status in ("failure", "skipped", "cancelled"):
            self.assertFalse(accepts("true", "success", "skipped", images=images, base=status))
            self.assertFalse(accepts("false", "skipped", "success", images=images, base="success", derived=status))
        self.assertTrue(accepts("true", "success", "skipped", images=images, base="success", derived="success"))
        self.assertTrue(accepts("true", "success", "skipped"))
        for status in ("failure", "skipped", "cancelled", ""):
            self.assertFalse(accepts("true", "success", "skipped", portable=status))
        self.assertFalse(accepts("true", "success", "skipped", result="failure"))
        self.assertTrue(accepts("false", "skipped", "skipped", mirror="123"))
        self.assertFalse(accepts("false", "skipped", "skipped", mirror="123", route="failure"))
        for status in ("skipped", "failure", "cancelled"):
            self.assertFalse(accepts("true", status, "skipped"))
            self.assertFalse(accepts("false", "skipped", status))
        self.assertFalse(accepts("true", "success", "success"))
        self.assertFalse(accepts("false", "success", "skipped"))
        self.assertTrue(accepts("false", "skipped", "success"))
