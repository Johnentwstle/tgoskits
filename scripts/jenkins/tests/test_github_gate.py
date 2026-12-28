"""Verify that a handoff never substitutes for completed Jenkins tests."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "github"), *sys.path]):
    import github_gate as gate


def output(data):
    # Display text can change independently of the gate protocol.
    return {"summary": "Any **presentation**", "text": "<!-- tgoskits:v1 " + json.dumps(data) + " -->"}


def controller(preflight=False, heartbeat=9999999999):
    return output(dict(preflight=preflight, heartbeat=heartbeat))


def grouped(check, phase, *entries):
    rows = [[key, result, "31s"] for key, result in entries]
    return dict(check, name="Jenkins / " + phase, output=output(rows))


class JenkinsGate(unittest.TestCase):
    def test_retry_accumulates_only_same_run_success_and_runs_blocked_checks(self):
        sha = "a" * 40
        parent = "Jenkins / CI"
        def result(attempt, conclusion):
            return dict(name=parent, head_sha=sha, app={"slug": "ci"}, id=attempt, output=controller(),
                        external_id=f"gh-42-{attempt}", status="completed", conclusion=conclusion)
        rows = [grouped(result(1, "success"), "AxVisor", ("qemu", "success")),
                dict(result(2, "failure"), output=controller(True)),
                grouped(result(2, "success"), "Preflight", ("lint", "success")),
                grouped(result(2, "failure"), "Workspace", ("build", "success"), ("std-tests", "failure")),
                grouped(result(2, "cancelled"), "StarryOS", ("board", "cancelled")),
                dict(grouped(result(2, "success"), "AxVisor", ("qemu", "success")), external_id="gh-43-2")]
        plan = {"static": [{"id": "lint"}], "workspace": [{"id": "std-tests"}, {"id": "build"}],
                "starry": [{"id": "board"}], "axvisor": [{"id": "qemu"}]}
        env = dict(TEST_SHA=sha, REQUEST_ID="gh-42-2", GITHUB_RUN_ID="42", GITHUB_RUN_ATTEMPT="3",
                   JENKINS_APP_SLUG="ci", SELECTED=json.dumps(plan), GITHUB_STEP_SUMMARY=os.devnull)
        with patch.dict(os.environ, env), patch("github_bridge.github_get") as get, patch.object(
                gate, "retry_failed") as submit, patch.object(gate.time, "sleep"):
            def page(records):
                return dict(total_count=len(records), check_runs=records)
            again = rows + [result(3, "failure"),
                            grouped(result(3, "success"), "Workspace", ("std-tests", "success")),
                            grouped(result(3, "failure"), "StarryOS", ("board", "failure")),
                            grouped(result(3, "success"), "AxVisor", ("qemu", "success"))]
            running = dict(result(3, None), status="in_progress", output=controller())
            get.side_effect = [page(rows), page(rows + [running])]
            with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, GITHUB_OUTPUT=tmp + "/output"):
                self.assertEqual(gate.main(handoff=True), 0)
                self.assertEqual(Path(tmp, "output").read_text().strip(), "handoff=gh-42-3")
            submit.assert_called_once()
            submit.reset_mock()
            with patch.dict(os.environ, RETRY_HANDOFF="gh-42-3"):
                get.side_effect = [page(rows), page(again)]
                self.assertEqual(gate.main(), 1)
            submit.assert_not_called()
            get.side_effect = [page(rows), page(again)]
            self.assertNotEqual(gate.main(), 0)
            self.assertEqual(submit.call_args.args[-1], {"std-tests", "board", "qemu"})
            submit.reset_mock()
            os.environ["GITHUB_RUN_ATTEMPT"] = "4"
            final = again + [result(4, "success"),
                             grouped(result(4, "success"), "StarryOS", ("board", "success"))]
            get.side_effect = [page(again), page(final)]
            self.assertEqual(gate.main(), 0)
            self.assertEqual(submit.call_args.args[-1], {"board"})
            submit.reset_mock()
            get.side_effect = [page(final)]
            with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, GITHUB_OUTPUT=tmp + "/output"):
                self.assertEqual(gate.main(handoff=True), 0)
                self.assertEqual(Path(tmp, "output").read_text().strip(), "handoff=verified")
            submit.assert_not_called()

            # A green progress row is not a final result. A later attempt
            # that omits it must not turn the workflow green.
            unfinished = grouped(dict(result(3, None), status="in_progress"),
                                 "AxVisor", ("qemu", "success"))
            interrupted = again[:-1] + [unfinished]
            retried = interrupted + final[-2:]
            completed = grouped(result(4, "success"), "AxVisor", ("qemu", "success"))
            get.side_effect = [page(interrupted), page(retried + [completed])]
            self.assertEqual(gate.main(), 0)
            self.assertEqual(submit.call_args.args[-1], {"board", "qemu"})
            incomplete = page(retried)
            get.side_effect = [incomplete, incomplete]
            self.assertNotEqual(gate.main(), 0)

            # A completed group can fail during finalization after every row passed.
            # A retry of another group must not conceal that failure.
            for conclusion in ("failure", "cancelled", "timed_out"):
                with self.subTest(conclusion=conclusion):
                    broken = again[:-1] + [dict(again[-1], conclusion=conclusion)]
                    get.side_effect = [page(broken), page(broken + final[-2:] + [completed])]
                    self.assertEqual(gate.main(), 0)
                    self.assertEqual(submit.call_args.args[-1], {"board", "qemu"})
                    incomplete = page(broken + final[-2:])
                    get.side_effect = [incomplete, incomplete]
                    self.assertNotEqual(gate.main(), 0)

            # The broken attempt only ran std-tests. The group's older build
            # result must not survive an unexplained group-level failure.
            broken = again.copy()
            broken[-3] = dict(again[-3], conclusion="failure")
            get.side_effect = [page(broken), page(broken + final[-2:] + [
                grouped(result(4, "success"), "Workspace", ("build", "success"), ("std-tests", "success"))])]
            self.assertEqual(gate.main(), 0)
            self.assertEqual(submit.call_args.args[-1], {"board", "build", "std-tests"})

    def test_failed_downstream_does_not_revoke_preflight(self):
        env = dict(TEST_SHA="a"*40, REQUEST_ID="gh-42-1", GITHUB_RUN_ID="42", GITHUB_RUN_ATTEMPT="1",
                   JENKINS_APP_SLUG="ci", SELECTED=json.dumps({"static": [{"id":"lint"}],
                   "workspace": [{"id":"clippy"}]}), GITHUB_STEP_SUMMARY=os.devnull)
        failure = dict(status="completed", output=controller(), conclusion="failure", id=1, external_id="gh-42-1",
                       app={"slug": "ci"}, head_sha=env["TEST_SHA"])
        rows = {"Jenkins / CI": failure, "Jenkins / Preflight": grouped(dict(failure, conclusion="success"), "Preflight", ("lint", "success")),
                "Jenkins / Workspace": grouped(failure, "Workspace", ("clippy", "failure"))}
        def response(*args, **kwargs):
            return dict(total_count=len(rows), check_runs=[dict(row, name=name) for name, row in rows.items()])
        with patch.dict(os.environ, env), patch("github_bridge.github_get", side_effect=response):
            # Green rows alone cannot confirm the child job's final result.
            self.assertEqual(gate.main(preflight=True), 1)
            with patch.dict(os.environ, GITHUB_RUN_ATTEMPT="2"), patch.object(gate, "retry_failed") as retry:
                self.assertEqual(gate.main(preflight=True), 1)
                with patch.object(gate.time, "sleep", side_effect=AssertionError("unconfirmed retry")):
                    self.assertEqual(gate.main(handoff=True), 1)
                    self.assertEqual(gate.main(), 1)
                retry.assert_not_called()
            failure["output"] = controller(True)
            self.assertEqual(gate.main(preflight=True), 0)
            self.assertEqual(gate.main(), 1)
            with patch.dict(os.environ, GITHUB_RUN_ATTEMPT="2"), patch.object(gate, "retry_failed") as retry:
                self.assertEqual(gate.main(preflight=True), 0)
                retry.assert_not_called()
            rows.pop("Jenkins / Preflight")
            self.assertEqual(gate.main(preflight=True), 1)

    def test_expired_controller_heartbeat_fails_closed(self):
        env = dict(TEST_SHA="a"*40, REQUEST_ID="gh-42-1", GITHUB_RUN_ID="42", GITHUB_RUN_ATTEMPT="1",
                   JENKINS_APP_SLUG="ci", SELECTED=json.dumps({"workspace": [{"id":"clippy"}]}),
                   GITHUB_STEP_SUMMARY=os.devnull)
        parent = dict(status="in_progress", external_id="gh-42-1", heartbeat=1000)
        with patch.dict(os.environ, env), patch.object(gate.time, "time", return_value=2000), patch.object(
                gate, "snapshot", return_value=({"Jenkins / CI": parent}, False)), patch.object(
                gate.time, "sleep", side_effect=AssertionError("stale controller")):
            self.assertEqual(gate.main(), 1)

        with patch.dict(os.environ, env), patch.object(gate, "snapshot", return_value=({}, False)), patch.object(
                gate.time, "monotonic", side_effect=[0, 1, 2, 800, 801, 802, 803, 804]), patch.object(
                gate.time, "sleep", side_effect=[None]):
            self.assertEqual(gate.main(), 1)

    def test_queued_is_not_running(self):
        self.assertEqual(gate.state({"status": "queued"}), "pending")
        self.assertEqual(gate.state({"status":"completed", "conclusion":"timed_out"}), "timed_out")

    def test_preflight_retry_waits_for_current_result(self):
        sha = "a" * 40
        plan = {"static": [{"id": "lint"}], "workspace": [{"id": "clippy"}]}
        base = dict(head_sha=sha, app={"slug": "ci"}, status="completed", conclusion="failure",
                    external_id="gh-42-1")
        rows = [dict(base, id=1, name="Jenkins / CI", output=controller()), grouped(dict(base, id=2), "Preflight", ("lint", "failure"))]
        running = dict(rows[0], id=3, external_id="gh-42-2", status="in_progress", conclusion=None, output=controller())
        passed = grouped(dict(rows[1], id=4, external_id="gh-42-2", conclusion="success"), "Preflight", ("lint", "success"))
        env = dict(TEST_SHA=sha, REQUEST_ID="gh-42-1", GITHUB_RUN_ID="42", GITHUB_RUN_ATTEMPT="2",
                   JENKINS_APP_SLUG="ci", SELECTED=json.dumps(plan), GITHUB_STEP_SUMMARY=os.devnull,
                   GITHUB_OUTPUT=os.devnull, ORIGINAL_BUILD="11", JENKINS_USER="user",
                   JENKINS_JOB_URL="http://localhost/job/ci", JENKINS_API_TOKEN="test")
        original = {"building": False, "actions": [{"parameters": [
            {"name": "CI_REF", "value": f"ci:{sha}:gh-42-1:full::::"}]}]}
        replies = [original, {"items": []}, {"allBuilds": []}]
        with patch.dict(os.environ, env), patch("github_bridge.github_get") as get, patch.object(
                gate.Jenkins, "request", side_effect=replies * 2), patch.object(
                gate.Jenkins, "submit", return_value=(17, 18)) as submit, patch.object(
                gate.Jenkins, "follow_build", return_value="SUBMITTED"), patch.object(gate.time, "sleep"):
            released = dict(running, output=controller(True))
            get.side_effect = [dict(total_count=len(page), check_runs=page) for page in
                               (rows, rows, rows + [running], rows + [released, passed])]
            self.assertEqual(gate.main(preflight=True), 0)
            submit.assert_called_once()
            self.assertTrue(submit.call_args.args[0]["CI_REF"].endswith(":retry=11.1.clippy,lint"))

            # Results can still see the previous failure after the Preflight
            # runner lost access to Checks. It must follow the same submission.
            submit.reset_mock()
            old = dict(total_count=len(rows), check_runs=rows)
            with tempfile.NamedTemporaryFile(mode="r") as output, patch.dict(os.environ, GITHUB_OUTPUT=output.name):
                get.side_effect = [old, *[OSError()] * 4]
                self.assertEqual(gate.main(preflight=True), 1)
                key = output.read().strip().removeprefix("handoff=")
                get.side_effect = [old, dict(total_count=3, check_runs=rows + [running])]
                with patch.dict(os.environ, RETRY_HANDOFF=key):
                    self.assertEqual(gate.main(handoff=True), 0)
            submit.assert_called_once()
            self.assertTrue(submit.call_args.args[0]["CI_REF"].endswith(":retry=11.1.clippy,lint"))

        # A previous cancellation after Preflight only needs downstream
        # work. Cancellation of the current attempt must still stop it.
        cancelled = [dict(rows[0], conclusion="cancelled", output=controller(True)),
                     grouped(dict(rows[1], conclusion="success"), "Preflight", ("lint", "success"))]
        old = dict(total_count=2, check_runs=cancelled)
        active = dict(total_count=3, check_runs=cancelled + [running])
        with (
            tempfile.NamedTemporaryFile(mode="r") as out,
            patch.dict(os.environ, env, GITHUB_OUTPUT=out.name),
            patch("github_bridge.github_get", side_effect=[old, old, active]),
            patch.object(gate.Jenkins, "request", side_effect=replies),
            patch.object(gate.Jenkins, "submit", return_value=(17, 18)) as submit,
            patch.object(gate.Jenkins, "follow_build", return_value="SUBMITTED"),
            patch.object(gate.time, "sleep"),
        ):
            with patch.dict(os.environ, GITHUB_RUN_ATTEMPT="1"):
                self.assertEqual(gate.main(preflight=True), 1)
                submit.assert_not_called()
            self.assertEqual(gate.main(preflight=True), 0)
            submit.assert_called_once()
            self.assertTrue(submit.call_args.args[0]["CI_REF"].endswith(":retry=11.1.clippy"))
            self.assertEqual(out.read().strip(), "handoff=gh-42-2")

    def test_retry_preserves_wire_parameters(self):
        sha = "a" * 40
        suffix = "incremental:" + "b"*40 + ":::" + "c"*40
        ref = f"ci:{sha}:gh-42-1:{suffix}"
        old = {"building": False, "actions": [{"parameters": [{"name": "CI_REF", "value": ref}]}]}
        env = dict(ORIGINAL_BUILD="11", GITHUB_RUN_ID="42", GITHUB_RUN_ATTEMPT="3",
                   JENKINS_JOB_URL="http://localhost/job/ci", JENKINS_USER="user", JENKINS_API_TOKEN="test")

        def record(attempt, *, running=True, job="ci", run=42, commit=sha):
            value = f"ci:{commit}:gh-{run}-{attempt}:{suffix}"
            return {"building": running, "task": {"url": f"http://localhost/job/{job}/"},
                    "actions": [{"parameters": [{"name": "CI_REF", "value": value}]}]}

        queue = [record(2, job="other"), record(2, run=421)]
        builds = [record(2, running=False), record(2, commit="d" * 40)]

        def responses(path, **kwargs):
            if "/queue/api/" in path:
                return {"items": queue}
            if "/ci/api/" in path:
                return {"allBuilds": builds}
            if path.endswith("/consoleText"):
                return b""
            return old

        with patch.dict(os.environ, env), patch.object(gate.Jenkins, "request", side_effect=responses), patch.object(
                gate.Jenkins, "submit", return_value=(17, 18)) as submit:
            with patch.object(gate.Jenkins, "follow_build", return_value="SUBMITTED") as follow:
                gate.retry_failed(sha, "gh-42-1", "ci", {"clippy"})
                self.assertEqual(follow.call_args.kwargs["retry_check"], (sha, "gh-42-3", "ci"))
            self.assertEqual(submit.call_args.args[0]["CI_REF"], f"ci:{sha}:gh-42-3:{suffix}:retry=11.1.clippy")
            with self.assertRaises(ValueError):
                gate.retry_failed(sha, "gh-43-1", "ci", {"clippy"})
            submit.assert_called_once()
            submit.reset_mock()
            for records in (queue, builds):
                records.append(record(2))
                with patch.object(gate, "write_handoff") as handoff, self.assertRaisesRegex(RuntimeError, "gh-42-2"):
                    gate.retry_failed(sha, "gh-42-1", "ci", {"clippy"}, preflight=True)
                handoff.assert_not_called()
                records.pop()
                records.append(record(3))
                with patch.object(gate.Jenkins, "recover_submission", return_value=(17, None)), patch.object(
                        gate.Jenkins, "poll", return_value={"executable": {"number": 18}}), patch.object(
                        gate.Jenkins, "follow_build", return_value="SUBMITTED") as follow:
                    gate.retry_failed(sha, "gh-42-1", "ci", {"clippy"})
                    self.assertEqual(follow.call_args.args[-2:], (17, 18))
                records.pop()
            submit.assert_not_called()

            def promoted(params, cancelled):
                cancelled.request(None, None)
                return 17, 18

            submit.side_effect = promoted
            params = dict(CI_REF=f"ci:{sha}:gh-42-3:{suffix}:retry=11.1.clippy", TEST_SCOPE="ci")
            actions = [{"parameters": [dict(name=k, value=v) for k, v in params.items()]}]
            running = dict(queueId=17, actions=actions, building=True, result=None)
            stopped = dict(running, building=False, result="ABORTED")
            submit.side_effect = None
            with patch.object(gate.Jenkins, "poll", return_value=running), patch(
                    "github_bridge.registered", return_value=True) as check:
                gate.retry_failed(sha, "gh-42-1", "ci", {"clippy"})
                check.assert_called_once_with(sha, "gh-42-3", scope="ci", failed_build=False)
            with patch.object(gate.Jenkins, "poll", return_value=stopped), patch(
                    "github_bridge.registered", return_value=False), patch(
                    "github_bridge.report_controller_failure"), self.assertRaisesRegex(RuntimeError, "#18"):
                gate.retry_failed(sha, "gh-42-1", "ci", {"clippy"})
            success = dict(running, building=False, result="SUCCESS")
            with self.subTest(check="delayed"), patch.object(gate.Jenkins, "poll", return_value=success), patch(
                    "github_bridge.Cancellation.wait", return_value=False), patch(
                    "github_bridge.registered", side_effect=[OSError(), False, True]):
                gate.retry_failed(sha, "gh-42-1", "ci", {"clippy"})
            with patch.object(gate.Jenkins, "poll", return_value=success), patch(
                    "github_bridge.Cancellation.wait", return_value=False), patch(
                    "github_bridge.registered", side_effect=[False] * 3), self.assertRaisesRegex(gate.RetryBusy, "#18"):
                gate.retry_failed(sha, "gh-42-1", "ci", {"clippy"})
            with patch.object(gate.Jenkins, "poll", side_effect=[running, stopped]) as poll, patch(
                    "github_bridge.registered", return_value=False), patch(
                    "github_bridge.time.monotonic", side_effect=[0] + [721] * 10), patch.object(
                    gate.Jenkins, "request", side_effect=lambda path, *args, **kw: responses(path)) as calls:
                with self.assertRaisesRegex(gate.RetryBusy, "#18"):
                    gate.retry_failed(sha, "gh-42-1", "ci", {"clippy"})
                stops = [c.args[0] for c in calls.call_args_list if c.args[0].endswith("/stop")]
                self.assertEqual(stops, ["/job/ci/18/stop"])
                self.assertEqual(poll.call_count, 2)
            submit.side_effect = promoted
            for first, reason in ((running, "during cancellation"), (dict(running, queueId=19), "does not match"),
                                  (dict(running, actions=[]), "does not match")):
                with patch.object(gate.Jenkins, "poll", side_effect=[first, stopped]), patch.object(
                        gate.Jenkins, "request", side_effect=lambda path, *args, **kw: responses(path)) as calls:
                    with self.assertRaisesRegex(RuntimeError, reason):
                        gate.retry_failed(sha, "gh-42-1", "ci", {"clippy"})
                    stops = [c.args[0] for c in calls.call_args_list if c.args[0].endswith("/stop")]
                    self.assertEqual(stops, ["/job/ci/18/stop"] if first is running else [])

    def test_later_page_contains_the_matching_build(self):
        old = dict(head_sha="old")
        current = dict(name="Jenkins / CI", head_sha="sha", output=controller(), external_id="gh-42-1", app={"slug": "ci"})
        pages = [dict(total_count=101, check_runs=[old] * 100), dict(total_count=101, check_runs=[current])]
        with patch("github_bridge.github_get", side_effect=pages) as get:
            checks, _ = gate.snapshot("sha", "gh-42-1", "ci", "Jenkins / CI", through=1)
            self.assertEqual(checks, {"Jenkins / CI": dict(current, preflight=False, heartbeat=9999999999)})
            self.assertIn("&page=2", get.call_args.args[0])
            # A new run inserted before page two can displace another attempt.
            get.side_effect = [pages[0], dict(total_count=102, check_runs=[old, current])]
            with self.assertRaises(ValueError):
                gate.snapshot("sha", "gh-42-1", "ci", "Jenkins / CI", through=1)

    def test_gate_tracks_only_this_attempt_and_requires_complete_results(self):
        sha = "a" * 40
        request = "gh-42-1"
        base = dict(head_sha=sha, external_id=request, app={"slug": "ci"}, status="completed", conclusion="success")
        parent = dict(base, name="Jenkins / CI", id=123, output=controller())
        child = grouped(dict(base, id=124), "Workspace", ("std-tests", "success"))
        stale = [dict(child, external_id="other"), dict(child, app={"slug": "other"}),
                 dict(child, head_sha="c" * 40)]
        plan = json.dumps({"workspace": [{"id": "std-tests"}]})
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, TEST_SHA=sha, GITHUB_RUN_ID="42", GITHUB_RUN_ATTEMPT="1",
                JENKINS_APP_SLUG="ci", REQUEST_ID=request, SELECTED=plan,
                GITHUB_STEP_SUMMARY=tmp + "/report"), patch.object(gate.time, "sleep") as sleep:
            def run(*pages):
                def page(rows):
                    return dict(total_count=len(rows), check_runs=rows)
                with patch("github_bridge.github_get", side_effect=[page(rows) for rows in pages]):
                    return gate.main()
            static = grouped(dict(base, id=125), "Preflight", ("formatting", "success"))
            running = dict(parent, status="in_progress", conclusion=None, output=controller())
            with patch.dict(os.environ, SELECTED=json.dumps({"static": [{"id": "formatting"}],
                                                             "workspace": [{"id": "std-tests"}]})):
                released = dict(running, output=controller(True))
                with patch("github_bridge.github_get", side_effect=[
                        dict(total_count=2, check_runs=[running, static]),
                        dict(total_count=2, check_runs=[released, static])]) as get:
                    self.assertEqual(gate.main(preflight=True), 0)
                    self.assertEqual(get.call_count, 2)
                with patch("github_bridge.github_get", return_value=dict(total_count=2, check_runs=[
                        running, grouped(dict(static, conclusion="failure"), "Preflight", ("formatting", "failure"))])):
                    self.assertNotEqual(gate.main(preflight=True), 0)
                failed = grouped(dict(static, conclusion="failure"), "Preflight", ("formatting", "failure"))
                report = Path(tmp, "report")
                report.write_text("")
                self.assertEqual(run([dict(parent, conclusion="failure"), failed]), 1)
                blocked = report.read_text()
                self.assertIn("std-tests · blocked by Preflight", blocked)
                self.assertNotIn("pending", blocked)
                report.write_text("")
                self.assertEqual(run([dict(parent, conclusion="failure", output=controller(True)), static]), 1)
                self.assertIn("std-tests · unconfirmed", report.read_text())
                self.assertNotIn("blocked by Preflight", report.read_text())
            with redirect_stdout(io.StringIO()) as progress:
                self.assertEqual(run([running, *stale], [running, *stale], [parent, child, *stale]), 0)
            self.assertEqual(progress.getvalue().count("Workspace"), 2)
            sleep.assert_called_with(30)
            summary = Path(tmp, "report").read_text()
            self.assertIn("Workspace", summary)
            self.assertIn("std-tests", summary)
            self.assertIn("/runs/124", summary)
            self.assertNotIn(request, summary)
            live = dict(child, status="in_progress", conclusion=None)
            with patch("github_bridge.github_get", return_value=dict(total_count=2, check_runs=[running, live])):
                progress, _ = gate.snapshot(sha, request, "ci", "Jenkins / CI", through=1)
                self.assertEqual(gate.state(progress["Jenkins / workspace / std-tests"]), "success")
            self.assertEqual(run([live], [parent, live], [parent, child]), 0)
            self.assertNotEqual(run([parent, *stale], [parent, *stale]), 0)
            self.assertNotEqual(run([parent, child, dict(child, id=125)]), 0)
            self.assertNotEqual(run([parent, dict(child, conclusion="failure")]), 0)
            self.assertNotEqual(run([dict(parent, conclusion="cancelled"), child]), 0)

            Path(tmp, "report").write_text("")
            plan = {"workspace": [{"id": "std-tests", "name": "Host tests"}, {"id": "lint"}]}
            with patch.dict(os.environ, SELECTED=json.dumps(plan)):
                self.assertNotEqual(run([dict(parent, conclusion="failure"),
                                         grouped(dict(child, conclusion="timed_out"), "Workspace",
                                                 ("std-tests", "timed_out"), ("lint", "cancelled"))]), 0)
            visible, details = Path(tmp, "report").read_text().split("<details>", 1)
            self.assertIn("[Host tests]", visible)
            self.assertIn("31s", visible)
            self.assertIn("/runs/124", visible)
            self.assertIn("timed out", visible.lower())
            self.assertIn("1 cancelled", details)
            self.assertIn("[lint]", details)
            self.assertIn("/runs/124", details)
            for invalid in (dict(child, output={}), dict(child, output={"text": "<!-- tgoskits:v1 [ -->"}),
                            dict(child, output=output([["std-tests", "success", "31s\nextra"]])),
                            grouped(child, "Workspace", ("std-tests", "unknown")),
                            grouped(child, "Workspace", ("std-tests", "failure")),
                            grouped(child, "Workspace", ("std-tests", "success"), ("std-tests", "success")),
                            grouped(child, "Workspace", ("std-tests", "success"), ("extra", "success"))):
                self.assertNotEqual(run([parent, invalid]), 0)
