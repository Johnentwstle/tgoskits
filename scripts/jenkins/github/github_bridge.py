"""Submit one CI selection and track the matching Jenkins build."""

import base64
import http.client
import json
import os
from pathlib import Path
import re
import signal
import sys
import time
import uuid
from urllib.parse import urlencode, urlsplit

sys.path.append(str(Path(__file__).resolve().parents[1]))
from planning.layout import PROJECTS
from reports.build_report import (ACTIONS, junit_counts, link, report, report_build,
                                  report_controller_failure, selected_checks)


class TemporaryFailure(RuntimeError):
    """An HTTP response that can be retried for a read, never for a submission."""


class Forbidden(RuntimeError):
    """The Jenkins identity cannot read an optional resource."""


class NotFound(RuntimeError):
    """The requested Jenkins resource is no longer available."""


TRANSIENT = (OSError, http.client.HTTPException, TemporaryFailure)


def jenkins_parameters(item):
    actions = item.get("actions") if isinstance(item, dict) else None
    if not isinstance(actions, list):
        return None
    actual = {}
    for action in actions:
        if not isinstance(action, dict) or "parameters" not in action:
            continue
        if not isinstance(action["parameters"], list):
            return None
        for param in action["parameters"]:
            if not isinstance(param, dict) or not isinstance(param.get("name"), str):
                return None
            name = param["name"]
            if name in actual and actual[name] != param.get("value"):
                return None
            actual[name] = param.get("value")
    return actual


class RetryBusy(RuntimeError):
    """Another attempt is still active in Jenkins."""


def retry_exists(client, sha, request, current):
    # Read the queue first so a request promoted to a build cannot slip between reads.
    fields = "actions[parameters[name,value]]"
    queue = client.request(f"{client.root}/queue/api/json?tree=items[task[url],{fields}]")["items"]
    builds = client.request(f"{client.url.path}/api/json?tree=allBuilds[building,{fields}]")["allBuilds"]
    run, first = request.rsplit("-", 1)
    pattern = re.compile(rf"ci:{re.escape(sha)}:{re.escape(run)}-([1-9][0-9]*):")
    for rows, queued in ((queue, True), (builds, False)):
        for row in rows:
            if queued and not client.queued_here(row):
                continue
            params = jenkins_parameters(row)
            if params is None:
                raise RuntimeError("Cannot verify Jenkins retry parameters")
            match = pattern.match(params.get("CI_REF") or "")
            if not match or int(match[1]) < int(first):
                continue
            key = f"{run}-{match[1]}"
            if key == current:
                return True
            if queued or row["building"]:
                raise RetryBusy(f"Jenkins request {key} is queued or running. Wait for it before retrying.")
    return False


def matches(item, params):
    actual = jenkins_parameters(item)
    if actual is None:
        return False
    return params.items() <= actual.items()


def github_get(path, *, first_page=False):
    """Require complete results unless searching for a positive match."""
    repo = os.environ["GITHUB_REPOSITORY"]
    url = urlsplit(os.environ["GITHUB_API_URL"])
    if url.scheme == "https":
        connection = http.client.HTTPSConnection
    elif url.scheme == "http" and url.hostname in ("127.0.0.1", "::1"):
        connection = http.client.HTTPConnection
    else:
        raise ValueError("Expected an HTTPS GitHub API endpoint")
    client = connection(url.hostname, url.port, timeout=5)
    try:
        client.request("GET", f"{url.path.rstrip('/')}/repos/{repo}/{path}", headers={
            "Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
            "User-Agent": "tgoskits-jenkins",
            "Accept": "application/vnd.github+json",
        })
        response = client.getresponse()
        if response.status != 200 or (not first_page and 'rel="next"' in response.getheader("Link", "")):
            raise ValueError("Incomplete GitHub API response")
        return json.load(response)
    finally:
        client.close()


def branch_pulls(branch):
    """Look up open PRs for this same-repository branch."""
    repo = os.environ["GITHUB_REPOSITORY"]
    query = urlencode(dict(state="open", head=f"{repo.split('/')[0]}:{branch}", per_page=100))
    pulls = github_get(f"pulls?{query}")
    if not isinstance(pulls, list):
        raise ValueError("Invalid GitHub PR listing")
    return [pr for pr in pulls if pr["state"] == "open"
            and pr["head"]["ref"] == branch
            and pr["head"]["repo"]["full_name"] == repo and pr["base"]["repo"]["full_name"] == repo]


def sibling_pr_run(branch, sha, *, wait=False):
    """Reuse only the latest active or successful run for this exact head, PR number and base revision."""
    query = urlencode(dict(event="pull_request", head_sha=sha, per_page=100))
    observed_pr = False
    for delay in ((0, 2, 4, 8, 16) if wait else (0,)):
        if delay:
            time.sleep(delay)
        # PR metadata and workflow runs can become visible at different times.
        pulls = branch_pulls(branch)
        if len(pulls) > 1:
            return None
        if not pulls:
            if delay and not observed_pr:
                return None
            continue
        observed_pr = True
        if pulls[0]["head"]["sha"] != sha:
            continue
        pr = pulls[0]
        if pr["base"]["ref"] not in ("main", "dev", "jenkins-test"):
            return None
        runs = github_get(f"actions/workflows/jenkins-ci.yml/runs?{query}")["workflow_runs"]
        for run in sorted(runs, key=lambda r: r["id"], reverse=True):
            if (run["event"] == "pull_request" and run["head_sha"] == sha and run["head_branch"] == branch
                    and run["head_repository"]["full_name"] == pr["head"]["repo"]["full_name"]
                    and type(run["id"]) is int and run["id"] > 0
                    and any(item["number"] == pr["number"] and item["head"]["sha"] == sha
                            and item["base"]["sha"] == pr["base"]["sha"] for item in run["pull_requests"])):
                if (run["status"] in ("queued", "in_progress", "requested", "waiting", "pending")
                        or (run["status"] == "completed" and run.get("conclusion") == "success")):
                    return run["id"]
                return None
    return None


def route_push():
    branch = os.environ["GITHUB_REF_NAME"]
    sha = os.environ["GITHUB_SHA"]
    try:
        run = sibling_pr_run(branch, sha, wait=True)
        if run:
            with open(os.environ["GITHUB_OUTPUT"], "a") as output:
                print(f"mirror={run}", file=output)
    except (OSError, KeyError, TypeError, ValueError, http.client.HTTPException):
        print("Cannot verify sibling PR. Keeping independent push CI.")


def workflow_request(run_id, attempt):
    key = f"{run_id}-{attempt}"
    if not re.fullmatch("[1-9][0-9]*-[1-9][0-9]*", key):
        raise ValueError("Invalid workflow identity")
    return key


def check_runs(sha, *, name=None):
    """Read the entire result set before choosing a run or a successful baseline."""
    query = urlencode({"check_name": name}) + "&" if name else ""
    total = None
    offset = 0
    while total is None or offset < total:
        path = f"commits/{sha}/check-runs?{query}filter=all&per_page=100&page={offset // 100 + 1}"
        data = github_get(path, first_page=True)
        rows = data["check_runs"]
        if total is None:
            total = data.get("total_count")
        if (type(total) is not int or total < 0 or total != data.get("total_count")
                or not isinstance(rows, list) or len(rows) != min(100, total - offset)):
            raise ValueError("Incomplete or changing GitHub Checks page")
        yield from rows
        offset += len(rows)


def registered(sha, request, *, require_success=False, failed_build=False, scope="ci"):
    """A green trigger alone is never evidence of successful tests."""
    slug = os.environ["JENKINS_APP_SLUG"]
    name = "Jenkins / " + ("CI" if scope == "ci" else scope)
    candidates = [r for r in check_runs(sha, name=name) if r["name"] == name and r["head_sha"] == sha
                  and (r.get("app") or {}).get("slug") == slug]
    if require_success and request.startswith("gh-"):
        # A Gate-only rerun reuses Trigger's outputs. Never skip a newer failed submission.
        prefix, limit = request.rsplit("-", 1)
        attempts = [int(m[1]) for r in candidates
                    if (m := re.fullmatch(re.escape(prefix) + "-([1-9][0-9]*)", r.get("external_id") or ""))
                    and int(m[1]) <= int(limit)]
        if attempts:
            request = f"{prefix}-{max(attempts)}"
    matching = [r for r in candidates if r.get("external_id") == request]
    if len(matching) != 1:
        return False
    check = matching[0]
    if failed_build:
        return (not require_success and check["status"] == "completed"
                and check["conclusion"] in ("failure", "cancelled", "timed_out"))
    return ((check["status"] == "completed" and check["conclusion"] == "success") or
            (not require_success and check["status"] == "in_progress"))


def successful_pushes(workflow, branch, commit=None, *, preferred=None, exclude=(), before_run=None):
    filters = dict(branch=branch, event="push", status="success", per_page=100)
    if commit:
        filters["head_sha"] = commit
    page = github_get(f"actions/workflows/{workflow}/runs?{urlencode(filters)}", first_page=True)
    runs = [r for r in page["workflow_runs"] if isinstance(r, dict)]
    if preferred:
        runs.sort(key=lambda r: r.get("head_sha") != preferred)
    # Bound latency when historical runs predate Jenkins Checks.
    remaining = 5
    for run in runs:
        sha = run.get("head_sha")
        if (run.get("head_branch") == branch and run.get("event") == "push"
                and run.get("display_title") == f"Jenkins CI · {branch} · push"
                and run.get("conclusion") == "success" and isinstance(sha, str)
                and re.fullmatch("[0-9a-f]{40}", sha) and sha != "0" * 40
                and (not commit or sha == commit) and sha not in exclude
                and (not before_run or 0 < run["id"] < before_run)):
            if not remaining:
                break
            remaining -= 1
            if registered(sha, "gh-" + workflow_request(run["id"], run["run_attempt"]), require_success=True):
                yield run


def earlier_clippy_base(branch, sha, before):
    # Only Clippy can use these snapshots; the other jobs still need full coverage.
    current = int(os.getenv("GITHUB_RUN_ID") or 0)
    if current:
        for run in successful_pushes("jenkins-ci.yml", branch, exclude=(sha, before), before_run=current):
            return run["head_sha"]
    comparison = github_get(f"compare/dev...{sha}", first_page=True)
    fork = comparison["merge_base_commit"]["sha"]
    if not re.fullmatch("[0-9a-f]{40}", fork) or fork == sha:
        return None
    # A pending dev build must not hide changes since the last green ancestor.
    dev = next(successful_pushes("jenkins-ci.yml", "dev", preferred=fork), None)
    if dev:
        candidate = dev["head_sha"]
        if candidate == fork:
            return fork
        history = github_get(f"compare/{candidate}...{fork}", first_page=True)
        if history["status"] == "ahead" and history["merge_base_commit"]["sha"] == candidate:
            return candidate
    return None


def push_parameters(sha):
    ref = os.environ["GITHUB_REF"]
    full = {"CI_REF": ref}
    if not ref.startswith("refs/heads/"):
        return full
    try:
        branch = ref.removeprefix("refs/heads/")
        pulls = branch_pulls(branch)
        if any(pr["head"]["sha"] != sha for pr in pulls):
            # The PR index may still show the previous tip just after a push.
            time.sleep(1)
            pulls = branch_pulls(branch)
            if not pulls or any(pr["head"]["sha"] != sha for pr in pulls):
                report("PR head could not be confirmed after retry. Running full CI once.")
                return full
        if len(pulls) > 1:
            report("Multiple PR targets for this push. Running full CI once.")
            return full
        if pulls:
            pr = pulls[0]
            base = pr["base"]
            if not base["ref"] or not re.fullmatch("[0-9a-f]{40}", base["sha"]):
                raise ValueError("Invalid PR base")
            report(f"Push matches PR #{pr['number']}. Using the cumulative PR diff.")
            return dict(CI_EVENT="push_pr", SINCE_REF=base["sha"])
    except (OSError, KeyError, TypeError, ValueError, http.client.HTTPException):
        report("Could not verify open PRs for this push. Running full CI once.")
        return full
    before = os.getenv("TEST_BASE_SHA", "")
    if re.fullmatch("[0-9a-f]{40}", before) and before != "0" * 40:
        try:
            if any(successful_pushes("jenkins-ci.yml", branch, before)):
                params = dict(CI_REF=ref, SINCE_REF=before)
                if os.getenv("TEST_FORCED") == "true":
                    params["CLIPPY_TREE_BASE"] = before
                return params
            candidate = earlier_clippy_base(branch, sha, before)
            if candidate:
                report(f"Full Jenkins plan. Clippy comparison candidate: `{candidate}`.")
                return dict(CI_REF=ref, CLIPPY_TREE_BASE=candidate)
        except (OSError, KeyError, TypeError, ValueError, http.client.HTTPException):
            pass
        report("Previous push success not verified. Running full CI.")
    return full


def request_id():
    """Use a stable identity for each workflow attempt."""
    if os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("GITHUB_RUN_ID"):
        key = f"{os.environ['GITHUB_REPOSITORY']}/{os.environ['GITHUB_RUN_ID']}/{os.environ['GITHUB_RUN_ATTEMPT']}"
        return uuid.uuid5(uuid.NAMESPACE_URL, "https://github.com/" + key).hex
    return uuid.uuid4().hex


def parameters(selection, sha):
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("Invalid revision")
    params = {"EXPECTED_SHA": sha, "REQUEST_ID": request_id()}
    if selection in ("full", "incremental"):
        # Mainline and manual checks keep the full matrix but compare Clippy
        # against the same revision as the native GitHub checks.
        event = os.getenv("GITHUB_EVENT_NAME")
        ref = os.getenv("GITHUB_REF", "")
        since = os.getenv("TEST_BASE_SHA", "")
        if (selection == "full" and (event == "workflow_dispatch" or
                (event == "push" and ref in ("refs/heads/dev", "refs/heads/main")))
                and re.fullmatch("[0-9a-f]{40}", since) and since != "0" * 40):
            return dict(params, CI_EVENT="full", PR_BASE_SHA="", SINCE_REF=since,
                        CI_REF=ref if event == "push" else "")
        # The hybrid workflow selects the comparison range independently of the trusted PR base.
        base = ""
        if os.getenv("GITHUB_EVENT_NAME") == "pull_request":
            base = os.getenv("PR_BASE_SHA", "")
            if not re.fullmatch("[0-9a-f]{40}", base) or base == "0" * 40:
                raise ValueError("Missing or invalid PR base revision")
        params.update(CI_EVENT=selection, PR_BASE_SHA=base)
        if selection == "incremental":
            if not re.fullmatch("[0-9a-f]{40}", since) or since == "0" * 40:
                raise ValueError("Missing or invalid comparison revision")
            params["SINCE_REF"] = since
    elif selection == "ci":
        event = os.getenv("GITHUB_EVENT_NAME", "workflow_dispatch")
        params["CI_EVENT"] = event
        if event == "pull_request":
            base = os.getenv("TEST_BASE_SHA", "")
            if not re.fullmatch("[0-9a-f]{40}", base) or base == "0" * 40:
                raise ValueError("Missing or invalid PR base revision")
            params.update(SINCE_REF=base)
        elif event == "push":
            params.update(push_parameters(sha))
    elif selection in ("cargo", "qemu", "qemu-standard", "sg2002", "visionfive2"):
        params["TEST_SCOPE"] = selection
    else:
        raise ValueError("Invalid test selection")
    return params


def build_parameters(params):
    """Encode an immutable trigger in CI_REF. Git branch names cannot contain colons."""
    ref = ":".join(("ci", params["EXPECTED_SHA"], params["REQUEST_ID"],
                    params.get("CI_EVENT", "workflow_dispatch"), params.get("SINCE_REF", ""),
                    params.get("CLIPPY_TREE_BASE", ""), params.get("CI_REF", "")))
    if "PR_BASE_SHA" in params:
        ref += ":" + params["PR_BASE_SHA"]
    result = {"CI_REF": ref}
    if "TEST_SCOPE" in params:
        result["TEST_SCOPE"] = params["TEST_SCOPE"]
    return result


PRIVATE = re.compile(
    r"password|passwd|secret|token|credential|authorization|cookie|private|api.?key|bearer|"
    r"qcls|tgci|(?:\d+\.){3}\d+|[a-f0-9]{48,}|##\[", re.I)


def public_check_name(title, check):
    if (isinstance(title, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .·_()+,-]{0,119}", title)
            and not PRIVATE.search(title)):
        return title
    return check


def read_plan(client, parent):
    checks = {}
    for phase, check, title in selected_checks(client, f"{client.url.path}/{parent}"):
        if not isinstance(title, str) or not title.strip():
            raise ValueError("missing check name")
        checks.setdefault(phase, []).append({"id": check, "name": public_check_name(title, check)})
    return checks


def plan_mismatch(expected, selected):
    """An incremental check can also be covered by its complete template."""
    actual = {phase: sorted(row["id"] for row in rows) for phase, rows in selected.items()}
    if "incremental" not in expected:
        return "" if actual == expected else "Jenkins CI plan mismatch"
    required = expected["required"]
    if not required or not actual.keys() <= PROJECTS.keys():
        return "Unexpected incremental Jenkins plan"
    missing = [f"{phase}/{check}" for phase, checks in required.items()
               for check, template in checks.items()
               if check not in actual.get(phase, []) and template not in actual.get(phase, [])]
    return "Missing delegated Jenkins checks: " + ", ".join(missing) if missing else ""


class Jenkins:
    def __init__(self, job, user, token):
        self.job = job.rstrip("/")
        self.url = urlsplit(self.job)
        url = self.url
        if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                or url.query or url.fragment or "/job/" not in url.path):
            raise ValueError("Expected a Jenkins job URL without credentials or query parameters")
        self.root = url.path.split("/job/", 1)[0]
        auth = base64.b64encode(f"{user}:{token}".encode()).decode()
        self.headers = {"Authorization": "Basic " + auth}

    def request(self, path, params=None, *, cancel=False, timeout=30, reader=None):
        # Always use the configured controller, including for queue locations.
        connection = (http.client.HTTPSConnection if self.url.scheme == "https"
                      else http.client.HTTPConnection)
        client = connection(self.url.hostname, self.url.port, timeout=2 if cancel else timeout)
        try:
            if params is None:
                client.request("GET", path, headers=self.headers)
            else:
                client.request("POST", path, urlencode(params), {
                    **self.headers, "Content-Type": "application/x-www-form-urlencoded"
                })
            response = client.getresponse()
            if cancel and params is not None and response.status in (200, 204, 302, 303, 404, 409):
                return
            if params is not None and response.status == 201:
                return urlsplit(response.getheader("Location", "")).path.rstrip("/")
            if params is None and response.status == 200:
                if reader:
                    return reader(response)
                try:
                    return json.load(response)
                except (json.JSONDecodeError, UnicodeDecodeError) as error:
                    raise TemporaryFailure("Invalid JSON from Jenkins") from error
            if params is None and response.status == 403:
                raise Forbidden("Jenkins returned HTTP 403")
            if params is None and response.status == 404:
                raise NotFound(f"Jenkins returned HTTP 404 for {path}")
            error = TemporaryFailure if response.status in (408, 429, 500, 502, 503, 504) else RuntimeError
            raise error(f"Jenkins returned HTTP {response.status} for {path}")
        except TRANSIENT:
            if not cancel or params is None:
                raise
            # The stop may have reached Jenkins. Confirm via the original queue
            # item or verified build, never resubmit the mutation.
            print("Cancellation response lost. Checking Jenkins state.", flush=True)
        finally:
            client.close()

    def poll(self, path, cancelled):
        # Bound a pending GET so cancellation can run before the runner kills the step.
        # Only retry reads, never submit a second build on a timeout.
        for attempt in range(4):
            stopping = cancelled.is_set()
            try:
                return self.request(path, cancel=stopping, timeout=3)
            except TRANSIENT:
                if attempt == 3 or (stopping and attempt >= 1):
                    raise
                cancelled.wait(0.25 * 2**attempt)

    def queued_here(self, row):
        task = row.get("task")
        return (isinstance(task, dict) and isinstance(task.get("url"), str)
                and urlsplit(task["url"]).path.rstrip("/") == self.url.path)

    def recover_submission(self, params, cancelled, *, expected_queue_id=None, cancel_sent=False):
        # Search both sides of the transition after a lost POST response.
        fields = "actions[parameters[name,value]]"
        queue = f"{self.root}/queue/api/json?tree=items[id,task[url],{fields}]"
        builds = f"{self.url.path}/api/json?tree=builds[number,queueId,{fields}]%7B0,30%7D"

        def lookup(path, key):
            # Retry in the outer loop so a failed endpoint cannot exhaust
            # the cancellation window before we check the other endpoint.
            try:
                page = self.request(path, cancel=cancelled.is_set(), timeout=3)
                if isinstance(page, dict) and isinstance(page.get(key), list):
                    return [row for row in page[key] if matches(row, params)]
            except Forbidden:
                # A known queue ID can still be verified against the job's builds.
                if key != "items" or expected_queue_id is None:
                    raise
            except (NotFound, *TRANSIENT):
                pass
            print(f"Jenkins {key} lookup unavailable during recovery", flush=True)
            return []

        for attempt in range(3):
            pending = [] if cancel_sent else lookup(queue, "items")
            recent = lookup(builds, "builds")
            started = [(row.get("queueId"), row.get("number")) for row in recent]
            queued = {row.get("id") for row in pending if self.queued_here(row)}
            if len(started) > 1 or len(queued | {qid for qid, _ in started}) > 1:
                raise RuntimeError("Ambiguous Jenkins submission. Check the request ID before retrying")
            if started or queued:
                qid, number = started[0] if started else (queued.pop(), None)
                if (type(qid) is not int or qid <= 0 or
                        (started and (type(number) is not int or number <= 0))):
                    raise RuntimeError("Invalid Jenkins submission identity")
                if expected_queue_id is not None and qid != expected_queue_id:
                    raise RuntimeError("Jenkins build does not match the original queue item")
                return qid, number
            if attempt < 2:
                # A cancellation during POST still needs the original request
                # to become visible before we can identify and stop it.
                time.sleep(0.5)
        if expected_queue_id is not None:
            raise RuntimeError(f"Build unconfirmed for Jenkins queue item {expected_queue_id}. Check the request ID")
        raise RuntimeError("Jenkins submission unconfirmed. Check the request ID before retrying")

    def child_progress(self, project, parent):
        """Read a bounded snapshot. Only the final reports determine the gate."""
        path = self.root + "/job/" + "/job/".join(project.split("/"))
        tree = "builds[number,building,result,actions[parameters[name,value],totalCount,failCount,skipCount]]%7B0,10%7D"
        data = self.request(f"{path}/api/json?tree={tree}", timeout=2)
        for item in data["builds"]:
            if not matches(item, {"CHECK_ID": "", "PARENT_BUILD": str(parent)}):
                continue
            number = item.get("number")
            status = "RUNNING" if item.get("building") else item.get("result")
            if type(number) is not int or status not in ("RUNNING", "SUCCESS", "FAILURE", "UNSTABLE", "ABORTED"):
                continue
            title = f"{project.split('/')[-1]} #{number} {status}"
            for action in item["actions"]:
                try:
                    total, bad, skipped = junit_counts(action)
                except ValueError:
                    continue
                return f"{title} · {total - bad - skipped} passed, {bad} failed, {skipped} skipped"
            return title

    def print_progress(self, number, cancelled):
        print(f"Jenkins #{number} RUNNING", flush=True)
        for project in PROJECTS.values():
            if cancelled.is_set():
                break
            try:
                status = self.child_progress(project, number)
            except (KeyError, TypeError, ValueError, RuntimeError, *TRANSIENT):
                continue
            if status:
                print(f"  {status}", flush=True)

    def submit(self, params, cancelled):
        if cancelled.is_set():
            raise RuntimeError("Cancelled before Jenkins submission")
        try:
            location = self.request(self.url.path + "/buildWithParameters", params, timeout=3)
        except TRANSIENT:
            location = ""
        match = re.fullmatch(re.escape(self.root) + r"/queue/item/([0-9]+)", location)
        if match:
            queue_id, number = int(match[1]), None
        else:
            report("Submission response unavailable. Looking up the original Jenkins request.")
            queue_id, number = self.recover_submission(params, cancelled)
        return self.wait_for_build(params, cancelled, queue_id, number)

    def wait_for_build(self, params, cancelled, queue_id, number):
        queue = f"{self.root}/queue/item/{queue_id}"
        print(f"Jenkins queue item {queue_id}", flush=True)
        queue_api = queue + "/api/json?tree=cancelled,executable[number]"
        cancel_deadline = None
        pending_retries = 2
        while number is None:
            try:
                item = self.poll(queue_api, cancelled)
            except (NotFound, *TRANSIENT):
                # A queue cancellation can race with Jenkins starting the build.
                # Send it at most once, then look for the original executable.
                if cancelled.is_set() and cancel_deadline is None:
                    cancel_deadline = time.monotonic() + 5
                    self.request(f"{self.root}/queue/cancelItem?id={queue_id}", {}, cancel=True)
                report(f"Queue item {queue_id} unavailable. Looking up the original Jenkins build.")
                _, number = self.recover_submission(
                    params, cancelled, expected_queue_id=queue_id, cancel_sent=cancel_deadline is not None
                )
                if number is not None:
                    break
                # The queue listing still confirms this exact request. Give the
                # item endpoint time to recover without repeating the submission.
                if not cancelled.is_set():
                    if not pending_retries:
                        raise RuntimeError(f"Build unconfirmed for Jenkins queue item {queue_id}. Check the request ID")
                    pending_retries -= 1
                    cancelled.wait(1)
                    continue
            else:
                pending_retries = 2
                if item.get("cancelled"):
                    raise RuntimeError("Jenkins queue item cancelled")
                if item.get("executable"):
                    number = int(item["executable"]["number"])
                    break
            if cancel_deadline is not None:
                if time.monotonic() >= cancel_deadline:
                    raise RuntimeError(f"Cancellation unconfirmed for queue item {queue_id}")
                time.sleep(0.2)
            elif cancelled.wait(5):
                # A queue item may have acquired an executable during cancellation.
                cancel_deadline = time.monotonic() + 5
                self.request(f"{self.root}/queue/cancelItem?id={queue_id}", {}, cancel=True)
                print(f"Rechecking queue item {queue_id} after cancellation", flush=True)

        return queue_id, number

    def follow(self, params, cancelled, *, handoff=False):
        sha, request = params["EXPECTED_SHA"], params["REQUEST_ID"]
        scope = params.get("TEST_SCOPE", "ci")
        params = build_parameters(params)
        expected = json.loads(os.environ["EXPECTED_JENKINS_PLAN"]) if handoff else None
        queue_id, number = self.submit(params, cancelled)
        return self.follow_build(params, cancelled, queue_id, number,
                                 handoff=(sha, request, scope, expected) if handoff else None)

    def follow_build(self, params, cancelled, queue_id, number, *, handoff=None, retry_check=None):
        """Verify a promoted queue item before following or stopping its build."""
        mismatch = ""
        cancel_deadline = None
        deadline = time.monotonic() + 12 * 60 if retry_check else None
        path = f"{self.url.path}/{number}"
        tree = "queueId,result,building,actions[parameters[name,value],totalCount,failCount,skipCount]"
        verified = None
        stop_requested = False
        registration_timeout = False
        status_retries = 2
        confirmation_retries = 2
        next_progress = 0
        while True:
            try:
                build = self.poll(f"{path}/api/json?tree={tree}", cancelled)
            except (NotFound, *TRANSIENT) as error:
                # Recover the same build across short controller outages. Never repeat the submission.
                if (status_retries and not cancelled.is_set()
                        and (deadline is None or time.monotonic() < deadline)):
                    status_retries -= 1
                    cancelled.wait(5)
                    continue
                if not verified or not verified["building"]:
                    raise RuntimeError(f"Status unconfirmed for Jenkins build #{number}. No stop sent.") from error
                if not stop_requested:
                    cancelled.request()
                    cancel_deadline = time.monotonic() + 5
                    self.request(path + "/stop", {}, cancel=True)
                    stop_requested = True
                    report(f"Status unavailable. Requested stop of Jenkins build #{number}.")
                    continue
                raise RuntimeError(f"Stop requested but unconfirmed for Jenkins build #{number}") from error
            status_retries = 2
            if build.get("queueId") != queue_id or not matches(build, params):
                raise RuntimeError("Jenkins build does not match the submitted request")
            if verified is None:
                report(link(f"Jenkins #{number}", f"{self.job}/{number}/"))
            verified = build
            if (retry_check or handoff) and not cancelled.is_set():
                # Both paths need this attempt's Check. Only the initial handoff needs a new plan.
                sha, request, scope = retry_check or handoff[:3]
                finished = not build["building"] and bool(build["result"])
                failed = finished and build["result"] != "SUCCESS"
                try:
                    ready = registered(sha, request, scope=scope, failed_build=failed)
                except (ValueError, *TRANSIENT):
                    ready = False
                if ready and not cancelled.is_set():
                    if retry_check:
                        return "SUBMITTED"
                    try:
                        checks = read_plan(self, number)
                        mismatch = plan_mismatch(handoff[3], checks)
                    except (NotFound, *TRANSIENT):
                        checks = None
                    except (ValueError, KeyError, TypeError, AttributeError):
                        checks = None
                        mismatch = "Invalid Jenkins CI plan"
                    if mismatch:
                        print(mismatch, flush=True)
                        cancelled.request()
                    elif checks and not cancelled.is_set():
                        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
                            print(f"build={number}", file=output)
                            print("request=" + request, file=output)
                            print("checks=" + json.dumps(checks), file=output)
                        report(f"Jenkins accepted the request. [View commit Checks](https://github.com/rcore-os/tgoskits/commit/{sha}/checks)")
                        return "SUBMITTED"
                if finished and not cancelled.is_set():
                    if not failed and confirmation_retries:
                        confirmation_retries -= 1
                        cancelled.wait(2)
                        continue
                    if retry_check:
                        if failed:
                            report_controller_failure(self, path)
                        raise RetryBusy(f"Jenkins #{number} finished before its retry Check could be confirmed.")
                    if not failed:
                        raise RuntimeError("Missing matching Jenkins check or plan")
                if retry_check and build["building"] and not cancelled.is_set() and time.monotonic() >= deadline:
                    registration_timeout = True
                    cancelled.request()
            if not build["building"] and build["result"]:
                result = build["result"]
                if mismatch:
                    raise RuntimeError(f"{mismatch}. Jenkins build #{number} ended with {result}")
                if registration_timeout:
                    raise RetryBusy(f"Retry Check registration timed out. Jenkins #{number} finished with {result}.")
                if cancelled.is_set():
                    raise RuntimeError(f"Jenkins build #{number} finished with {result} during cancellation")
                report_build(self, path, result, build["actions"], number)
                return result
            if ACTIONS and not handoff and not retry_check and not cancelled.is_set() and time.monotonic() >= next_progress:
                self.print_progress(number, cancelled)
                next_progress = time.monotonic() + 60
            if stop_requested:
                if time.monotonic() >= cancel_deadline:
                    raise RuntimeError(f"Stop requested but unconfirmed for Jenkins build #{number}")
                time.sleep(0.2)
            elif cancelled.wait(5 if handoff or retry_check else 15):
                cancel_deadline = cancel_deadline or time.monotonic() + 5
                self.request(path + "/stop", {}, cancel=True)
                stop_requested = True
                print(f"Requested stop of Jenkins build #{number}", flush=True)


class Cancellation:
    """Signal handlers must not acquire a lock held by the interrupted wait."""

    def __init__(self):
        self.requested = False

    def request(self, signum=None, frame=None):
        self.requested = True

    def is_set(self):
        return self.requested

    def wait(self, timeout):
        deadline = time.monotonic() + timeout
        while not self.requested:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(remaining, 0.1))
        return self.requested


def run():
    required = ("JENKINS_JOB_URL", "JENKINS_USER", "JENKINS_API_TOKEN", "TEST_SHA", "TEST_SELECTION")
    missing = [key for key in required if not os.getenv(key)]
    if missing:
        raise ValueError("Missing configuration: " + ", ".join(missing))
    selection = os.environ["TEST_SELECTION"]
    sha = os.environ["TEST_SHA"]
    params = parameters(selection, sha)
    client = Jenkins(os.environ["JENKINS_JOB_URL"], os.environ["JENKINS_USER"],
                     os.environ["JENKINS_API_TOKEN"])
    cancelled = Cancellation()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, cancelled.request)
    handoff = sys.argv[1:] == ["--handoff"]
    if handoff:
        params["REQUEST_ID"] = "gh-" + workflow_request(os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"])
    report(f"### {selection} · `{sha}`")
    report(f"Jenkins request ID: `{params['REQUEST_ID']}`")
    if selection == "qemu-standard":
        report("Standard QEMU scope excludes LoongArch LVZ checks.")
    if handoff:
        if not os.getenv("JENKINS_APP_SLUG") or not os.getenv("GITHUB_TOKEN"):
            raise ValueError("Configure JENKINS_APP_SLUG and GitHub Checks read access")
        # A failed Trigger can leave a live build without any handoff outputs.
        # Check all attempts of this run, including retries of an earlier plan.
        run, attempt = params["REQUEST_ID"].rsplit("-", 1)
        if attempt != "1" and retry_exists(client, sha, run + "-1", params["REQUEST_ID"]):
            raise RetryBusy(f"Jenkins request {params['REQUEST_ID']} already exists. Check Jenkins before retrying.")
        result = client.follow(params, cancelled, handoff=True)
        return 0 if result == "SUBMITTED" and not cancelled.is_set() else 1
    result = client.follow(params, cancelled)
    report(f"Result: **{result}**")
    return 0 if result == "SUCCESS" and not cancelled.is_set() else 1


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--route-push"]:
            route_push()
        else:
            sys.exit(run())
    except (OSError, ValueError, RuntimeError, KeyError, http.client.HTTPException) as error:
        detail = str(error)
        if ACTIONS:
            # Transport errors can contain controller addresses or response text.
            if isinstance(error, (OSError, http.client.HTTPException)):
                detail = type(error).__name__
            url = os.getenv("JENKINS_JOB_URL", "")
            if url:
                try:
                    host = urlsplit(url).hostname
                except ValueError:
                    host = None
                detail = detail.replace(url, "[Jenkins]")
                if host:
                    detail = detail.replace(host, "[Jenkins]")
        report(f"Jenkins bridge failed: {detail}")
        sys.exit(1)
