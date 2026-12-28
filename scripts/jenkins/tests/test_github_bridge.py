"""Exercise the bridge against a local Jenkins API without a controller."""

import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import Mock, patch
from urllib.parse import parse_qsl, urlsplit

SCRIPT = Path(__file__).resolve().parents[1] / "github/github_bridge.py"
JOB = "/ci/job/tests"
SHA = "a" * 40
QUEUE_RACES = ("race", "stale-race", "missing-item-race", "missing-item-wrong",
               "queue-outage", "queue-outage-after-cancel")


class WorkflowGate(unittest.TestCase):
    def test_push_waits_only_for_matching_pr_workflow(self):
        import sys
        with patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]):
            import github_bridge as bridge
        repo = {"full_name": "rcore-os/tgoskits"}
        pr = dict(number=7, head=dict(sha=SHA, ref="dev", repo=repo),
                  base=dict(ref="main", sha="b" * 40, repo=repo))
        run = dict(id=123, head_sha=SHA, head_branch="dev", event="pull_request",
                   head_repository=repo, status="in_progress", pull_requests=[pr])
        with patch.object(bridge, "branch_pulls", return_value=[pr]), patch.object(
                bridge, "github_get", return_value={"workflow_runs": [run]}):
            self.assertEqual(bridge.sibling_pr_run("dev", SHA), 123)
            for key, value in [("head_sha", "c" * 40), ("status", "completed"),
                               ("pull_requests", []), ("head_repository", {"full_name": "fork/repo"})]:
                with patch.dict(run, {key: value}):
                    self.assertIsNone(bridge.sibling_pr_run("dev", SHA))

            with patch.dict(run, status="completed", conclusion="success"):
                self.assertEqual(bridge.sibling_pr_run("dev", SHA), 123)
                with patch.dict(run, conclusion="failure"):
                    self.assertIsNone(bridge.sibling_pr_run("dev", SHA))

        with (patch.object(bridge, "branch_pulls", return_value=[]),
              patch.object(bridge.time, "sleep") as sleep):
            self.assertIsNone(bridge.sibling_pr_run("dev", SHA, wait=True))
            sleep.assert_called_once_with(2)
        stale = dict(pr, head=dict(pr["head"], sha="d" * 40))
        with (patch.object(bridge, "branch_pulls", side_effect=[[], [stale], [pr], [pr]]),
              patch.object(bridge, "github_get", side_effect=[{"workflow_runs": []}, {"workflow_runs": [run]}]),
              patch.object(bridge.time, "sleep")):
            self.assertEqual(bridge.sibling_pr_run("dev", SHA, wait=True), 123)

    def test_handoff_rejects_incomplete_or_ambiguous_retry_plans(self):
        with patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]):
            import github_bridge as bridge
        client = bridge.Jenkins("http://localhost/job/ci", "user", "test")
        row = dict(id="check", phase="workspace", name="Test")
        for plan in ([], [dict(row, name="")], [dict(row, phase="other")],
                     [dict(row, id="bad id")], [row, dict(row, phase="static")]):
            with self.subTest(plan=plan), patch.object(client, "request", return_value=plan):
                with self.assertRaises(ValueError):
                    bridge.read_plan(client, 11)

    def test_only_stop_the_verified_build_on_plan_mismatch(self):
        with patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]):
            import github_bridge as bridge
        client = bridge.Jenkins("http://localhost/job/ci", "user", "test")
        params = dict(EXPECTED_SHA=SHA, REQUEST_ID="gh-42-1")
        ref = bridge.build_parameters(params)["CI_REF"]
        actions = [{"parameters": [{"name": "CI_REF", "value": ref}]}]
        build = dict(queueId=7, building=True, actions=actions)
        expected = {"workspace": ["std-tests"]}
        with (patch.object(client, "submit", return_value=(7, 11)),
              patch.object(client, "poll") as poll, patch.object(client, "request") as post,
              patch.object(bridge, "registered", return_value=True),
              patch.object(bridge, "read_plan", return_value={"workspace": [{"id": "other"}]}),
              tempfile.TemporaryDirectory() as tmp,
              patch.dict(os.environ, GITHUB_OUTPUT=tmp + "/output", EXPECTED_JENKINS_PLAN=json.dumps(expected))):
            poll.side_effect = [dict(build, queueId=8)]
            with self.assertRaisesRegex(RuntimeError, "does not match"):
                client.follow(params, bridge.Cancellation(), handoff=True)
            post.assert_not_called()
            poll.side_effect = [dict(build, actions=[])]
            with self.assertRaisesRegex(RuntimeError, "does not match"):
                client.follow(params, bridge.Cancellation(), handoff=True)
            post.assert_not_called()
            poll.side_effect = [build, dict(build, building=False, result="ABORTED")]
            with self.assertRaisesRegex(RuntimeError, "plan mismatch"):
                client.follow(params, bridge.Cancellation(), handoff=True)
            post.assert_called_once_with("/job/ci/11/stop", {}, cancel=True)
            self.assertFalse(Path(tmp, "output").exists())
            post.reset_mock()
            poll.side_effect = [build]
            with patch.object(bridge, "read_plan", return_value={"workspace": [{"id": "std-tests"}]}):
                self.assertEqual(client.follow(params, bridge.Cancellation(), handoff=True), "SUBMITTED")
            post.assert_not_called()
            self.assertIn("request=gh-42-1", Path(tmp, "output").read_text())

    def test_handoff_requires_the_app_and_this_attempt(self):
        with patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]):
            import github_bridge as bridge
        with patch.dict(os.environ, GITHUB_REPOSITORY="example/project", JENKINS_APP_SLUG="jenkins-example"):
            request = "gh-" + bridge.workflow_request(42, 2)
            check = dict(name="Jenkins / CI", head_sha=SHA, app={"slug": "jenkins-example"},
                         status="in_progress", conclusion=None, external_id=request)
            with patch.object(bridge, "github_get", return_value={"total_count": 1, "check_runs": [check]}):
                self.assertTrue(bridge.registered(SHA, request))
                self.assertFalse(bridge.registered(SHA, "gh-" + bridge.workflow_request(42, 1)))
                self.assertFalse(bridge.registered(SHA, request, require_success=True))
                check.update(status="completed", conclusion="failure")
                self.assertFalse(bridge.registered(SHA, request))
                # A build can finish before the first poll. Its failed Check
                # still belongs to Gate, but must never qualify as a baseline.
                client = bridge.Jenkins("http://localhost/job/ci", "user", "test")
                params = dict(EXPECTED_SHA=SHA, REQUEST_ID=request, TEST_SCOPE="ci")
                wire = bridge.build_parameters(params)
                actions = [{"parameters": [dict(name=k, value=v) for k, v in wire.items()]}]
                build = dict(queueId=17, actions=actions, building=False, result="FAILURE")
                plan = {"workspace": [dict(id="check", name="Test")]}
                with (
                    tempfile.TemporaryDirectory() as tmp,
                    patch.dict(os.environ, GITHUB_OUTPUT=tmp + "/out", EXPECTED_JENKINS_PLAN='{"workspace":["check"]}'),
                    patch.object(client, "submit", return_value=(17, 18)),
                    patch.object(client, "poll", return_value=build),
                    patch.object(client, "request", return_value=[dict(phase="workspace", id="check", name="Test")]),
                    patch.object(bridge, "report_build"),
                ):
                    self.assertEqual(client.follow(params, bridge.Cancellation(), handoff=True), "SUBMITTED")
                    output = Path(tmp, "out").read_text()
                    self.assertIn("build=18", output)
                    self.assertIn("request=" + request, output)
                    self.assertIn("checks=" + json.dumps(plan), output)
                    self.assertFalse(bridge.registered(SHA, request, require_success=True))
                    check.update(conclusion="success")
                    self.assertEqual(client.follow(params, bridge.Cancellation(), handoff=True), "FAILURE")
                    self.assertEqual(Path(tmp, "out").read_text(), output)
                    build.update(result="SUCCESS")
                    with (patch.object(bridge.Cancellation, "wait", return_value=False),
                          patch.object(bridge, "registered", side_effect=[False, True, True]),
                          patch.object(bridge, "read_plan", side_effect=[bridge.NotFound(), plan]),
                          patch.object(client, "submit", return_value=(17, 18)) as submit):
                        self.assertEqual(client.follow(params, bridge.Cancellation(), handoff=True), "SUBMITTED")
                        submit.assert_called_once()
                        self.assertEqual(Path(tmp, "out").read_text(), output * 2)
                self.assertTrue(bridge.registered(SHA, request, require_success=True))
                for bad in (dict(app={"slug": "other"}), dict(head_sha="b"*40), dict(name="other")):
                    with patch.dict(check, bad):
                        self.assertFalse(bridge.registered(SHA, request))

    def test_status_outage_recovers_or_stops_only_a_verified_running_build(self):
        with patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]):
            import github_bridge as bridge
        client = bridge.Jenkins("http://localhost/job/ci", "user", "test")
        params = {"CI_REF": "request"}
        actions = [{"parameters": [{"name": "CI_REF", "value": "request"}]}]
        running = dict(queueId=17, actions=actions, building=True, result=None)
        retry = (SHA, "gh-42-2", "ci")
        with (patch.object(bridge.Cancellation, "wait", lambda cancel, _: cancel.is_set()),
              patch.object(bridge, "registered", side_effect=[False, True]),
              patch.object(client, "poll", side_effect=[bridge.NotFound(), running, OSError(), running]),
              patch.object(client, "request") as post):
            self.assertEqual(client.follow_build(params, bridge.Cancellation(), 17, 18, retry_check=retry),
                             "SUBMITTED")
            post.assert_not_called()
        finished = dict(running, building=False, result="SUCCESS")
        for state, previous in (("unknown", []), ("running", [running]), ("finished", [finished])):
            with (self.subTest(state=state),
                  patch.object(bridge.Cancellation, "wait", lambda cancel, _: cancel.is_set()),
                  patch.object(bridge, "registered", return_value=False),
                  patch.object(client, "poll", side_effect=previous + [OSError()] * 10),
                  patch.object(client, "request") as post):
                with self.assertRaisesRegex(RuntimeError, "unconfirmed.*#18"):
                    client.follow_build(params, bridge.Cancellation(), 17, 18, retry_check=retry)
                if state == "running":
                    post.assert_called_once_with("/job/ci/18/stop", {}, cancel=True)
                else:
                    post.assert_not_called()

    def test_rerun_and_lazy_clippy_baseline(self):
        with patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]):
            import github_bridge as bridge
        run = dict(id=42, run_attempt=2, head_sha=SHA, head_branch="dev", event="push",
                   conclusion="success", display_title="Jenkins CI · dev · push")
        first = dict(name="Jenkins / CI", external_id="gh-42-1", head_sha=SHA,
                     app={"slug": "ci"}, status="completed", conclusion="success")
        with patch.dict(os.environ, JENKINS_APP_SLUG="ci", GITHUB_REPOSITORY="example/project", GITHUB_RUN_ID=""), patch.object(bridge, "github_get") as get:
            get.side_effect = [dict(merge_base_commit=dict(sha=SHA)),
                               dict(workflow_runs=[run, dict(run, id=41, head_sha="b"*40)]),
                               dict(total_count=1, check_runs=[first])]
            self.assertEqual(bridge.earlier_clippy_base("topic", "c"*40, ""), SHA)
            self.assertEqual(get.call_count, 3)
            get.side_effect = [dict(workflow_runs=[dict(run, id=i) for i in range(1, 101)])]
            with patch.object(bridge, "registered", return_value=False) as verify:
                self.assertFalse(list(bridge.successful_pushes("jenkins-ci.yml", "dev")))
                self.assertLessEqual(verify.call_count, 5)
            unrelated = dict(first, external_id="gh-41-1")
            page = dict(total_count=101, check_runs=[unrelated] * 100)
            get.side_effect = [page, dict(total_count=101, check_runs=[first])]
            self.assertTrue(bridge.registered(SHA, "gh-42-2", require_success=True))
            self.assertIn("page=2", get.call_args.args[0])
            get.side_effect = [dict(page, check_runs=[first] + [unrelated] * 99),
                               dict(total_count=101, check_runs=[dict(first, external_id="gh-42-2", conclusion="failure")])]
            self.assertFalse(bridge.registered(SHA, "gh-42-2", require_success=True))
            for newer in (dict(first, external_id="gh-42-2", conclusion="failure"),
                          dict(first, external_id="gh-42-2", status="in_progress")):
                get.side_effect = [dict(workflow_runs=[run]), dict(total_count=2, check_runs=[first, newer])]
                self.assertFalse(list(bridge.successful_pushes("jenkins-ci.yml", "dev")))

    def test_hybrid_request_keeps_pr_control_separate_from_comparison(self):
        with patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]):
            import github_bridge as bridge
        with patch.dict(os.environ, {"GITHUB_EVENT_NAME": "pull_request", "TEST_BASE_SHA": "b" * 40}, clear=True):
            with self.assertRaisesRegex(ValueError, "PR base"):
                bridge.parameters("full", SHA)
            os.environ["PR_BASE_SHA"] = "c" * 40
            for mode, since in (("full", ""), ("incremental", "b" * 40)):
                wire = bridge.build_parameters(bridge.parameters(mode, SHA))
                self.assertEqual(set(wire), {"CI_REF"})
                self.assertEqual(wire["CI_REF"].split(":")[3:], [mode, since, "", "", "c" * 40])
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "comparison"):
                bridge.parameters("incremental", SHA)
            wire = bridge.build_parameters(bridge.parameters("full", SHA))
            self.assertEqual(wire["CI_REF"].split(":")[3:], ["full", "", "", "", ""])
            for event in ("push", "workflow_dispatch"):
                os.environ.update(GITHUB_EVENT_NAME=event, GITHUB_REF="refs/heads/dev", TEST_BASE_SHA="b" * 40)
                wire = bridge.build_parameters(bridge.parameters("full", SHA))
                ref = "refs/heads/dev" if event == "push" else ""
                self.assertEqual(wire["CI_REF"].split(":")[3:], ["full", "b" * 40, "", ref, ""])


def cancellable_bridge():
    """Allow the parent to invoke the registered handler when Docker denies kill(2)."""
    def forward():
        data = os.read(0, 1)
        if data:
            signal.getsignal(data[0])(data[0], None)

    threading.Thread(target=forward, daemon=True).start()
    sys.path.insert(0, str(SCRIPT.parent))
    runpy.run_path(str(SCRIPT), run_name="__main__")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path == JOB + "/buildWithParameters":
            self.server.submissions += 1
            data = self.rfile.read(int(self.headers["Content-Length"]))
            self.server.params = dict(parse_qsl(data.decode()))
            if self.server.case.startswith("lost-submit"):
                if self.server.case.startswith("lost-submit-cancel"):
                    self.server.ready.set()
                    self.server.cancel_sent.wait(3)
                self.close_connection = True
                return
            self.send_response(201)
            self.send_header("Location", "/ci/queue/item/7/")
        else:
            self.server.stops.append(self.path)
            if self.server.case == "lost-ack":
                self.close_connection = True
                return
            self.send_response(409 if self.server.case == "race" and "cancelItem" in self.path else 302)
        self.end_headers()

    def do_GET(self):
        case = self.server.case
        if case == "checkout-error" and self.path == JOB + "/11/consoleText":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ERROR: Error cloning remote repo 'origin'\n"
                             b"private.example GnuTLS recv error (-110)\n"
                             b"curl 28 Failed to connect to private.example port 443\nFinished: FAILURE\n")
            return
        if case == "checkout-error" and ("/artifact/" in self.path or "/testReport/" in self.path):
            self.send_error(404)
            return
        if self.path.startswith("/repos/example/project/pulls?"):
            self.server.queries.append((dict(parse_qsl(urlsplit(self.path).query)),
                                        self.headers.get("Authorization")))
            if self.server.pulls is None:
                self.send_error(503)
                return
            response = self.server.pulls
            if isinstance(response, tuple):
                response = response[len(self.server.queries) - 1]
        elif self.path.startswith("/repos/example/project/actions/workflows/jenkins-ci.yml/runs?"):
            response = {"workflow_runs": [dict(id=42, run_attempt=1, head_branch="topic", head_sha="c" * 40, display_title="Jenkins CI · topic · push",
                                               event="push", conclusion="success")]}
        elif case == "handoff" and self.path.startswith("/repos/example/project/commits/"):
            response = {"total_count": 1, "check_runs": [dict(name="Jenkins / CI", head_sha=SHA, app={"slug": "ci"},
                        status="in_progress", conclusion=None, external_id=self.server.params["CI_REF"].split(":")[2])]}
        elif self.path.startswith("/repos/example/project/commits/"):
            request = "42-1"
            response = {"total_count": 1, "check_runs": [dict(name="Jenkins / CI", head_sha="c" * 40, app={"slug": "ci"},
                        status="completed", conclusion="success", external_id="gh-" + request)]}
        elif self.path.startswith("/ci/queue/api/json?") or self.path.startswith(JOB + "/api/json?"):
            def actions(params):
                return [{"parameters": [{"name": k, "value": v} for k, v in params.items()]}]

            if case == "handoff":
                if self.path.startswith("/ci/queue/"):
                    response = {"items": []}
                else:
                    ref = f"ci:{SHA}:gh-42-1:workflow_dispatch:::"
                    response = {"allBuilds": [dict(building=self.server.previous_active,
                                                    actions=actions({"CI_REF": ref}))]}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())
                return
            other = dict(self.server.params, CI_REF="other")
            if self.path.startswith("/ci/queue/"):
                if case == "lost-submit-cancel-queue-outage":
                    if self.server.queue_reply is None:
                        self.send_error(503)
                    else:
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(self.server.queue_reply)
                    return
                if case == "missing-item-no-list":
                    self.send_error(403)
                    return
                task = {"url": "http://localhost" + JOB + "/"}
                items = [dict(id=5, task={}), dict(id=6, task=task, actions=actions(other))]
                if case in ("lost-submit-queue", "missing-item-promoted", "missing-item-pending", "recover-cancel", "recover-cancel-build-outage"):
                    items.append(dict(id=7, task=task, actions=actions(self.server.params)))
                if case == "recover-cancel-wrong":
                    items.append(dict(id=8, task=task, actions=actions(self.server.params)))
                response = {"items": items}
            else:
                builds = [dict(number=10, queueId=6, actions=actions(other))]
                self.server.lookups += 1
                visible = case not in ("missing-item-promoted", "lost-submit-queue", "lost-submit-cancel-missing", "missing-item-pending")
                if case.startswith("recover-cancel"):
                    self.server.ready.set()
                    self.server.cancel_sent.wait(3)
                    if case == "recover-cancel-build-outage":
                        self.send_error(503)
                        return
                    visible = False
                delayed = case in ("lost-submit-cancel", "missing-item-race")
                if visible and (not delayed or self.server.lookups > 1):
                    builds.append(dict(number=11, queueId=8 if case == "missing-item-wrong" else 7,
                                       actions=actions(self.server.params)))
                if case == "lost-submit-ambiguous":
                    builds.append(dict(number=12, queueId=8, actions=actions(self.server.params)))
                response = {"builds": builds}
        elif self.path == JOB + "/11/artifact/jenkins-children.json":
            if case == "no-children":
                self.send_error(404)
                return
            response = {"TGOSKits/ArceOS/tgoskits-arceos": 7}
            if case != "partial":
                response["TGOSKits/Common/tgoskits-workspace"] = 12
            if case.startswith("preflight-"):
                response = {"TGOSKits/Common/tgoskits-preflight": 6}
        elif self.path == JOB + "/11/artifact/target/jenkins/report/selected-checks.json":
            response = [{"id": "driver-smoke", "phase": "arceos"}]
            response.extend({"id": name, "phase": "workspace"} for name in ("lint", "std", "api"))
            if case == "handoff":
                for row in response:
                    row["name"] = row["id"]
                response[0]["name"] = "QEMU · Smoke"
                response[1]["name"] = "http://10.1.2.3"
                response[2]["name"] = "private token"
            if case.startswith("preflight-"):
                response.append({"id": "check-public-api-docs", "phase": "static"})
            if case == "preflight-partial":
                response.append({"id": "formatting", "phase": "static"})
        elif self.path.startswith("/ci/job/TGOSKits/job/Common/job/tgoskits-preflight/6/testReport/api/json?"):
            if case == "preflight-no-junit":
                self.send_error(404)
                return
            failure = {"className": "checks.check-public-api-docs", "status": "FAILED"}
            if "errorDetails" in self.path:
                failure["errorDetails"] = "check failed (exit 1) [node=qcls1-04]"
                if case == "preflight-partial":
                    failure["errorDetails"] = "Infrastructure failure during checkout [node=qcls1-04]"
                elif case == "preflight-timeout":
                    failure["errorDetails"] = "check timed out [node=qcls1-04]"
            response = {"passCount": 0, "failCount": 1, "skipCount": 0, "suites": [{"cases": [failure]}]}
        elif self.path.startswith("/ci/job/TGOSKits/job/ArceOS/job/tgoskits-arceos/7/testReport/api/json?"):
            failed = case in ("FAILURE", "child-failed", "UNSTABLE")
            cases = [{"className": "checks.driver-smoke", "status": "SKIPPED"},
                     {"className": "checks.driver-smoke", "status": "PASSED"}]
            if failed:
                cases.append({"className": "checks.driver-smoke", "status": "REGRESSION",
                              "errorDetails": "check interrupted or timed out. Invalid check results: "
                                              "private debug text [node=qcls2-01]"})
                if case == "UNSTABLE":
                    cases[-1]["errorDetails"] = "Board group failed (SIGILL) [node=qcls2-01]"
            response = {"passCount": 1, "failCount": int(failed), "skipCount": 1,
                        "suites": [{"cases": cases}]}
        elif self.path.startswith("/ci/job/TGOSKits/job/Common/job/tgoskits-workspace/12/testReport/api/json?"):
            if case in ("FAILURE", "child-404"):
                self.send_error(404)
                return
            keys = ["lint", "std", "api"]
            if case == "wrong-check":
                keys[-1] = "unplanned"
            cases = [{"className": "checks." + key, "status": "PASSED"} for key in keys]
            response = {"passCount": 3, "failCount": 0, "skipCount": 0, "suites": [{"cases": cases}]}
        elif self.path.startswith("/ci/queue/item/7/api/json?"):
            if case.startswith("recover-cancel") and not self.server.stops:
                self.send_error(503)
                return
            if case == "queue-outage" or (case == "queue-outage-after-cancel" and self.server.stops):
                self.server.ready.set()
                self.server.cancel_sent.wait(3)
                self.send_error(503)
                return
            if case in ("waiting", *QUEUE_RACES) and not self.server.stops:
                response = {}
                self.server.ready.set()
            elif case == "missing-item-promoted" and self.server.lookups:
                response = {"executable": {"number": 11}}
            elif case.startswith("missing-item"):
                self.send_error(404)
                return
            elif case in ("waiting", "recover-cancel", "recover-cancel-build-outage"):
                response = {"cancelled": True}
            else:
                response = {"executable": {"number": 11}}
        elif self.path.startswith(JOB + "/11/api/json?"):
            if case == "cancel-read" and not self.server.ready.is_set():
                self.server.ready.set()
                self.server.cancel_sent.wait(3)
                self.close_connection = True
                return
            if case == "read-503" and not self.server.ready.is_set():
                self.server.ready.set()
                self.send_error(503)
                return
            if case == "cancel-outage" and self.server.ready.is_set():
                self.close_connection = True
                return
            params = self.server.params.copy()
            if case == "stale-race":
                params["CI_REF"] = "other"
            if case in params:
                params[case] = "stale"
            response = {
                "queueId": 8 if case in ("wrong-queue", "missing-item-wrong") else 7,
                "actions": [{"totalCount": 2, "skipCount": 0, "failCount": int(case == "failed-tests")}, {"parameters": [
                    {"name": key, "value": value} for key, value in params.items()
                ]}],
                "building": case in ("running", *QUEUE_RACES, "lost-ack", "cancel-read",
                                     "cancel-outage", "lost-submit-cancel", "lost-submit-cancel-queue-outage"),
                "result": case if case in ("FAILURE", "UNSTABLE", "ABORTED") else "SUCCESS",
            }
            if case == "handoff":
                response.update(building=True, result=None)
            if case == "checkout-error":
                response.update(result="FAILURE")
                response["actions"].pop(0)
            if case in ("null-total", "no-report"):
                response["actions"][0] = {"totalCount": None, "failCount": 0, "skipCount": 0}
            if case == "skipped-pipeline":
                response["actions"][0].update(totalCount=None, skipCount=1)
            if case.startswith("preflight-"):
                response.update(result="FAILURE")
                response["actions"][0].update(totalCount=None if case == "preflight-null-total" else 1,
                                               failCount=int(case != "preflight-conflict"))
            if JOB + "/11/stop" in self.server.stops:
                response.update(building=False, result="ABORTED")
            if case in ("running", "lost-ack", "cancel-outage"):
                self.server.ready.set()
        elif self.path.startswith(JOB + "/11/testReport/api/json?"):
            response = {} if case == "no-report" else {"passCount": 2, "skipCount": 0, "failCount": 0}
            if case == "preflight-null-total":
                response.update(passCount=0, failCount=1)
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(response).encode())


class BridgeTest(unittest.TestCase):
    def execute(self, case, selection="cargo", *, pulls=None, queue_reply=None, previous_active=False, **inputs):
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            server.case = case
            server.previous_active = previous_active
            server.submissions = 0
            server.lookups = 0
            server.queue_reply = queue_reply
            server.pulls = pulls
            server.queries = []
            server.ready = threading.Event()
            server.cancel_sent = threading.Event()
            server.stops = []
            worker = threading.Thread(target=server.serve_forever, args=(0.01,))
            worker.start()
            env = dict(
                PATH=os.environ["PATH"], TEST_SELECTION=selection, TEST_SHA=SHA,
                GITHUB_REPOSITORY="example/project", GITHUB_TOKEN="github-local", JENKINS_APP_SLUG="ci",
                GITHUB_API_URL=f"http://127.0.0.1:{server.server_port}",
                JENKINS_JOB_URL=f"http://127.0.0.1:{server.server_port}{JOB}/",
                JENKINS_USER="test", JENKINS_API_TOKEN="local", **inputs,
            )
            cancellation = case.startswith(("lost-submit-cancel", "recover-cancel")) or case in (
                "waiting", "running", *QUEUE_RACES, "lost-ack", "cancel-read", "cancel-outage")
            args = ["-c", "from test_github_bridge import cancellable_bridge; cancellable_bridge()"] if cancellation else [SCRIPT]
            if case == "handoff":
                args.append("--handoff")
            proc = subprocess.Popen([sys.executable, *args], cwd=Path(__file__).parent, env=env,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                forward = None
                if cancellation:
                    self.assertTrue(server.ready.wait(5))
                    sig = signal.SIGTERM if case == "race" else signal.SIGINT
                    try:
                        proc.send_signal(sig)
                    except PermissionError:
                        forward = chr(sig)
                    server.cancel_sent.set()
                output, _ = proc.communicate(input=forward, timeout=5)
            finally:
                server.shutdown()
                worker.join()
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
            if previous_active:
                self.assertEqual(server.submissions, 0, output)
                self.assertEqual(proc.returncode, 1, output)
                self.assertIn("gh-42-1", output)
                return
            success = ("handoff", "SUCCESS", "null-total", "read-503", "lost-submit-build",
                       "lost-submit-queue", "missing-item", "missing-item-promoted", "missing-item-no-list")
            self.assertEqual(proc.returncode, 0 if case in success else 1, output)
            self.assertEqual(server.submissions, 1)
            if inputs.get("GITHUB_EVENT_NAME") == "push":
                self.assertEqual(len(server.queries), len(pulls) if isinstance(pulls, tuple) else 1)
                query, auth = server.queries[0]
                self.assertEqual(auth, "Bearer github-local")
                self.assertEqual(query["head"], "example:topic")
                self.assertEqual(query["state"], "open")
            else:
                self.assertFalse(server.queries)
            self.assertLessEqual(set(server.params), {"CI_REF", "TEST_SCOPE"})
            prefix, sha, request, event, since, tree, ref = server.params["CI_REF"].split(":")
            self.assertEqual((prefix, sha), ("ci", SHA))
            self.assertRegex(request, "^gh-42-2$" if case == "handoff" else "^[a-f0-9]{32}$")
            params = dict(server.params, CI_EVENT=event)
            if since:
                params["SINCE_REF"] = since
            if tree:
                params["CLIPPY_TREE_BASE"] = tree
            if ref:
                params["CI_REF"] = ref
            else:
                del params["CI_REF"]
            return params, server.stops, output

    def test_trigger_exits_while_jenkins_is_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "outputs"
            inputs = dict(GITHUB_ACTIONS="true", GITHUB_RUN_ID="42", GITHUB_RUN_ATTEMPT="2",
                          GITHUB_OUTPUT=str(path), EXPECTED_JENKINS_PLAN=json.dumps({
                              "workspace": ["api", "lint", "std"], "arceos": ["driver-smoke"]}))
            self.execute("handoff", "ci", previous_active=True, **inputs)
            self.assertFalse(path.exists())
            _, stops, output = self.execute("handoff", "ci", **inputs)
            fields = dict(line.split("=", 1) for line in path.read_text().splitlines())
            self.assertRegex(fields["request"], "^gh-42-2$")
            self.assertIn(fields["request"], output)
            plan = json.loads(fields["checks"])
            self.assertEqual(set(plan), {"arceos", "workspace"})
            self.assertEqual(plan["arceos"], [{"id": "driver-smoke", "name": "QEMU · Smoke"}])
            self.assertEqual([row["name"] for row in plan["workspace"]], ["lint", "std", "api"])
        self.assertFalse(stops)
        self.assertIn(f"/commit/{SHA}/checks", output)
        self.assertNotIn("127.0.0.1", output)
        self.assertNotIn("SUCCESS", output)

    def test_routes_and_result(self):
        for selection in ("cargo", "qemu", "qemu-standard", "sg2002", "visionfive2"):
            with self.subTest(selection=selection):
                params, stops, output = self.execute("SUCCESS", selection)
                self.assertEqual(params["TEST_SCOPE"], selection)
                self.assertNotIn("BOARD", params)
                self.assertFalse(stops)
                self.assertIn("Jenkins #11", output)
                self.assertIn("2 total, 0 failed, 0 skipped", output)
        for result in ("FAILURE", "UNSTABLE", "ABORTED"):
            self.assertIn(result, self.execute(result)[2])

    def test_early_checkout_failure(self):
        _, _, output = self.execute("checkout-error", "ci", GITHUB_ACTIONS="true")
        self.assertIn("Git checkout failed", output)
        self.assertIn("TLS connection interrupted", output)
        self.assertIn("connection timed out", output)
        self.assertIn("No tests were started.", output)
        self.assertNotIn("Incomplete child reports", output)
        self.assertNotIn("private.example", output)
        with patch.object(sys, "path", [str(SCRIPT.parents[1]), *sys.path]):
            from reports import build_report
        client = Mock()
        client.request.return_value = b"fatal: unable to access 'https://private.example': GnuTLS recv error (-110)"
        with patch.object(build_report, "report") as publish:
            build_report.report_controller_failure(client, "/build")
            publish.assert_called_once_with("Git checkout failed · TLS connection interrupted")
            publish.reset_mock()
            client.request.return_value += b"\nJenkins checkout verified\nERROR: Invalid plan"
            build_report.report_controller_failure(client, "/build")
            publish.assert_not_called()
            for marker, cause in ((b"Git bootstrap timed out", "connection timed out"),
                                  ("ERROR: Git checkout failed · remote fetch failed".encode(), "remote fetch failed")):
                client.request.return_value = marker + b"\nprivate.example"
                build_report.report_controller_failure(client, "/build")
                publish.assert_called_once_with("Git checkout failed · " + cause)
                publish.reset_mock()
            client.request.return_value = b"Git bootstrap timed out\nJenkins bootstrap verified\nInvalid plan"
            build_report.report_controller_failure(client, "/build")
            publish.assert_not_called()

    def test_actions_reports_without_internal_links(self):
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "summary"
            _, _, output = self.execute("preflight-failed", "ci", GITHUB_ACTIONS="true",
                                        GITHUB_STEP_SUMMARY=str(summary))
            for text in (output, summary.read_text()):
                self.assertIn("Jenkins #11", text)
                self.assertIn("tgoskits-preflight #6", text)
                self.assertIn("check-public-api-docs", text)
                self.assertNotIn("127.0.0.1", text)
                self.assertNotIn("qcls1-04", text)

        _, _, output = self.execute("preflight-partial", "ci", GITHUB_ACTIONS="true")
        self.assertIn("Git checkout failed", output)
        self.assertNotIn("qcls1-04", output)

    def test_progress_matches_parent_and_excludes_replays(self):
        sys.path.insert(0, str(SCRIPT.parent))
        try:
            client = runpy.run_path(str(SCRIPT))["Jenkins"]("https://example.org/job/ci", "u", "t")
        finally:
            sys.path.pop(0)
        def child(number, check, parent):
            return {"number": number, "building": True, "actions": [
                {"parameters": [{"name": "CHECK_ID", "value": check},
                                {"name": "PARENT_BUILD", "value": parent}]},
                {"totalCount": 3, "failCount": 1, "skipCount": 0}]}
        client.request = lambda path, timeout: {"builds": [
            child(9, "other", "11"), child(8, "", "12"), child(7, "", "11")]}
        self.assertEqual(client.child_progress("TGOSKits/Common/tgoskits-workspace", 11),
                         "tgoskits-workspace #7 RUNNING · 2 passed, 1 failed, 0 skipped")

    def test_failure_reports_only_failed_checks_with_a_console_fallback(self):
        _, _, success = self.execute("SUCCESS", "ci")
        self.assertIn("4 passed, 0 failed, 1 skipped", success)
        _, _, gated = self.execute("preflight-failed", "ci")
        self.assertIn("Preflight failed", gated)
        self.assertIn("2 downstream pipelines did not run", gated)
        self.assertIn("/checks/check-public-api-docs/test.log", gated)
        self.assertIn("qcls1-04", gated)
        self.assertIn("exit 1", gated)
        self.assertIn("tgoskits-workspace", gated)
        self.assertIn("tgoskits-arceos", gated)
        self.assertNotIn("Incomplete child reports", gated)
        self.assertIn("**FAILURE**", gated)
        self.assertIn("timed out · qcls1-04", self.execute("preflight-timeout", "ci")[2])
        _, _, partial = self.execute("preflight-partial", "ci")
        self.assertIn("Git checkout failed · qcls1-04", partial)
        self.assertIn("Missing check reports", partial)
        self.assertIn("formatting", partial)
        self.assertIn("2 downstream pipelines did not run", partial)
        self.assertNotIn("**Checks and board groups**", partial)
        for case in ("preflight-no-junit", "preflight-null-total"):
            with self.subTest(case=case):
                _, _, blocked = self.execute(case, "ci")
                self.assertIn("2 downstream pipelines did not run", blocked)
                self.assertIn("/tgoskits-preflight/6/console", blocked)
                self.assertNotIn("**Checks and board groups**", blocked)
                if case == "preflight-no-junit":
                    self.assertIn("JUnit unavailable", blocked)
        _, _, conflict = self.execute("preflight-conflict", "ci")
        self.assertIn("Incomplete child reports", conflict)
        self.assertNotIn("Blocked by Preflight", conflict)
        _, _, output = self.execute("FAILURE")
        self.assertIn("1 passed, 1 failed, 1 skipped", output)
        self.assertIn("interrupted or timed out", output)
        self.assertIn("invalid board report", output)
        self.assertIn("qcls2-01", output)
        self.assertNotIn("private debug text", output)
        self.assertIn("board group failed · SIGILL · qcls2-01", self.execute("UNSTABLE")[2])
        self.assertIn("Incomplete child reports", output)
        child = "/ci/job/TGOSKits/job/ArceOS/job/tgoskits-arceos/7"
        self.assertIn(child + "/artifact/target/jenkins/checks/driver-smoke/test.log", output)
        self.assertNotIn("/checks/pass/", output)
        self.assertNotIn("invalid/../other", output)
        self.assertIn("/ci/job/TGOSKits/job/Common/job/tgoskits-workspace/12/console", output)
        self.assertIn("**FAILURE**", output)

    def test_controller_receives_pr_base_without_legacy_scope(self):
        params, _, _ = self.execute("SUCCESS", "ci", GITHUB_EVENT_NAME="pull_request",
                                    TEST_BASE_SHA="b" * 40, GITHUB_BASE_REF="jenkins-test")
        self.assertEqual(params["SINCE_REF"], "b" * 40)
        self.assertEqual(params["CI_EVENT"], "pull_request")
        self.assertNotIn("TEST_SCOPE", params)

    def test_forced_push_requires_verified_branch_and_commit(self):
        sys.path.insert(0, str(SCRIPT.parent))
        try:
            import github_bridge as bridge
        finally:
            sys.path.pop(0)
        ref, before = "refs/heads/topic", "c" * 40
        ok = dict(id=42, run_attempt=1, head_sha=before, head_branch="topic", event="push", conclusion="success",
                  display_title="Jenkins CI · topic · push")
        with (patch.dict(os.environ, GITHUB_REPOSITORY="example/project", TEST_BASE_SHA=before, TEST_FORCED="true", GITHUB_REF=ref),
              patch.object(bridge, "branch_pulls", return_value=[]),
              patch.object(bridge, "registered", return_value=True) as registered,
              patch.object(bridge, "github_get") as get):
            get.return_value = dict(workflow_runs=[ok])
            self.assertEqual(bridge.push_parameters(SHA), dict(CI_REF=ref, SINCE_REF=before, CLIPPY_TREE_BASE=before))
            registered.assert_called_once_with(before, "gh-" + bridge.workflow_request(42, 1), require_success=True)
            for wrong in (dict(display_title="Jenkins CI · dev · push"), dict(head_sha=SHA), dict(head_branch="dev"), dict(event="pull_request"),
                          dict(conclusion="cancelled")):
                get.return_value = dict(workflow_runs=[dict(ok, **wrong)])
                self.assertEqual(bridge.push_parameters(SHA), dict(CI_REF=ref))
            older, fork = "d" * 40, "e" * 40
            recent = dict(workflow_runs=[
                dict(ok, head_sha=SHA, id=99),
                dict(ok, head_sha=older, id=101),
                dict(ok, head_sha=older, id=97),
            ])
            empty = dict(workflow_runs=[])
            with patch.dict(os.environ, GITHUB_RUN_ID="100"):
                get.side_effect = [empty, recent]
                self.assertEqual(bridge.push_parameters(SHA), dict(CI_REF=ref, CLIPPY_TREE_BASE=older))
                for conclusion in ("success", "cancelled"):
                    get.side_effect = [
                        empty, empty, dict(merge_base_commit=dict(sha=fork)),
                        dict(workflow_runs=[dict(ok, head_branch="dev", display_title="Jenkins CI · dev · push", head_sha=fork,
                                                 conclusion=conclusion)]),
                    ]
                    expected = dict(CI_REF=ref)
                    if conclusion == "success":
                        expected["CLIPPY_TREE_BASE"] = fork
                    self.assertEqual(bridge.push_parameters(SHA), expected)
                for status in ("ahead", "diverged"):
                    get.side_effect = [
                        empty, empty, dict(merge_base_commit=dict(sha=fork)),
                        dict(workflow_runs=[dict(ok, head_branch="dev", display_title="Jenkins CI · dev · push", head_sha=older)]),
                        dict(status=status, merge_base_commit=dict(sha=older)),
                    ]
                    expected = dict(CI_REF=ref)
                    if status == "ahead":
                        expected["CLIPPY_TREE_BASE"] = older
                    self.assertEqual(bridge.push_parameters(SHA), expected)
            with patch.dict(os.environ, TEST_FORCED="false", GITHUB_RUN_ID="100"):
                get.side_effect = [dict(workflow_runs=[dict(ok, conclusion="cancelled")]), recent]
                self.assertEqual(bridge.push_parameters(SHA), dict(CI_REF=ref, CLIPPY_TREE_BASE=older))
                get.side_effect = OSError()
                self.assertEqual(bridge.push_parameters(SHA), dict(CI_REF=ref))
            get.side_effect = OSError()
            self.assertEqual(bridge.push_parameters(SHA), dict(CI_REF=ref))

    def test_push_prefers_the_matching_open_pr(self):
        def submit(pulls):
            params, _, _ = self.execute("SUCCESS", "ci", pulls=pulls, GITHUB_EVENT_NAME="push",
                                        GITHUB_REF="refs/heads/topic", TEST_BASE_SHA="c" * 40)
            return params

        repo = {"full_name": "example/project"}
        head = dict(repo=repo, ref="topic", sha=SHA)
        pr = dict(number=17, state="open", head=head, base=dict(repo=repo, ref="dev", sha="b" * 40))
        stale = dict(pr, head=dict(head, sha="f" * 40))
        unrelated = [
            dict(pr, state="closed"),
            dict(pr, head=dict(head, ref="other")),
            dict(pr, head=dict(head, repo={"full_name": "fork/project"})),
        ]
        params = submit([*unrelated, pr])
        self.assertEqual(params["CI_EVENT"], "push_pr")
        self.assertEqual(params["SINCE_REF"], "b" * 40)
        self.assertNotIn("CI_REF", params)
        refreshed = submit(([stale], [pr]))
        self.assertEqual(refreshed["CI_EVENT"], "push_pr")
        self.assertEqual(refreshed["SINCE_REF"], "b" * 40)
        params = submit(unrelated)
        self.assertEqual(params["CI_EVENT"], "push")
        self.assertEqual(params["SINCE_REF"], "c" * 40)
        self.assertEqual(params["CI_REF"], "refs/heads/topic")
        other = dict(pr, number=18, base=dict(repo=repo, ref="main", sha="d" * 40))
        for pulls in (None, [pr, other], ([stale], [stale])):
            with self.subTest(pulls=pulls):
                params = submit(pulls)
                self.assertEqual(params["CI_EVENT"], "push")
                self.assertNotIn("SINCE_REF", params)

    def test_rejects_inconsistent_success(self):
        self.assertIn("SUCCESS with failed tests", self.execute("failed-tests")[2])
        self.assertIn("skipped a selected pipeline", self.execute("skipped-pipeline")[2])
        self.assertIn("conflicts with child test results", self.execute("child-failed")[2])
        for case in ("partial", "no-children", "child-404", "wrong-check"):
            with self.subTest(case=case):
                output = self.execute(case)[2]
                self.assertIn("Incomplete child reports", output)
                self.assertNotIn("**Checks and board groups**", output)

    def test_missing_junit_total(self):
        self.assertIn("2 total, 0 failed, 0 skipped", self.execute("null-total", "sg2002")[2])
        self.assertIn("Incomplete JUnit", self.execute("no-report", "sg2002")[2])

    def test_rejects_unrelated_success(self):
        for field in ("wrong-queue", "CI_REF", "TEST_SCOPE"):
            with self.subTest(field=field):
                _, stops, output = self.execute(field)
                self.assertFalse(stops)
                self.assertIn("does not match", output)

    def test_cancels_only_the_current_operation(self):
        self.assertEqual(self.execute("waiting")[1], ["/ci/queue/cancelItem?id=7"])
        for case in ("running", "lost-ack", "cancel-read"):
            with self.subTest(case=case):
                _, stops, output = self.execute(case)
                self.assertEqual(stops, [JOB + "/11/stop"])
                self.assertIn("ABORTED", output)
        _, stops, output = self.execute("cancel-outage")
        self.assertEqual(stops, [JOB + "/11/stop"])
        self.assertIn("unconfirmed", output)

    def test_recovers_only_one_matching_submission_without_resubmitting(self):
        for case in ("read-503", "lost-submit-queue", "lost-submit-build", "missing-item", "missing-item-no-list"):
            with self.subTest(case=case):
                _, stops, output = self.execute(case)
                self.assertFalse(stops)
                self.assertIn("Jenkins #11", output)
        _, stops, output = self.execute("lost-submit-ambiguous")
        self.assertFalse(stops)
        self.assertIn("Ambiguous", output)
        for case, reply in (("lost-submit-cancel", None), ("lost-submit-cancel-queue-outage", None),
                            ("lost-submit-cancel-queue-outage", b'{"items":'),
                            ("lost-submit-cancel-queue-outage", b'{"items":[null]}')):
            with self.subTest(case=case, reply=reply):
                _, stops, output = self.execute(case, queue_reply=reply)
                self.assertEqual(stops, [JOB + "/11/stop"])
                self.assertIn("ABORTED", output)
        _, stops, output = self.execute("lost-submit-cancel-missing")
        self.assertFalse(stops)
        self.assertIn("submission unconfirmed", output)
        _, stops, output = self.execute("missing-item-promoted")
        self.assertFalse(stops)
        self.assertIn("Jenkins #11", output)
        _, stops, output = self.execute("missing-item-pending")
        self.assertFalse(stops)
        self.assertIn("unconfirmed for Jenkins queue item 7", output)

    def test_cancel_while_leaving_queue(self):
        for case in ("recover-cancel", "recover-cancel-build-outage", "recover-cancel-wrong"):
            with self.subTest(case=case):
                _, stops, output = self.execute(case)
                if case != "recover-cancel-wrong":
                    self.assertEqual(stops, ["/ci/queue/cancelItem?id=7"])
                    self.assertIn("queue item cancelled", output)
                else:
                    self.assertFalse(stops)
                    self.assertIn("does not match", output)
        for case in ("race", "missing-item-race", "queue-outage", "queue-outage-after-cancel"):
            with self.subTest(case=case):
                _, stops, output = self.execute(case)
                self.assertEqual(stops, ["/ci/queue/cancelItem?id=7", JOB + "/11/stop"])
                self.assertIn("ABORTED", output)
        for case in ("stale-race", "missing-item-wrong"):
            with self.subTest(case=case):
                _, stops, output = self.execute(case)
                self.assertEqual(stops, ["/ci/queue/cancelItem?id=7"])
                self.assertIn("does not match", output)


if __name__ == "__main__":
    unittest.main()
