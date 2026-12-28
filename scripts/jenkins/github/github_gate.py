"""Verify the complete Checks plan and retry unsuccessful rows on an intranet runner."""

from collections import Counter
import http.client
import json
import os
import re
import signal
import sys
import time

from github_bridge import (Cancellation, Jenkins, RetryBusy, check_runs, jenkins_parameters,
                           public_check_name, retry_exists)

PHASES = {"static": "Preflight", "workspace": "Workspace", "arceos": "ArceOS",
          "starry": "StarryOS", "axvisor": "AxVisor"}
REPO = "https://github.com/rcore-os/tgoskits"
GROUPS = {"Jenkins / " + label: phase for phase, label in PHASES.items()}


def record(run):
    """Read the versioned machine record, never the visible Markdown."""
    text = (run.get("output") or {}).get("text") or ""
    prefix = "<!-- tgoskits:v1 "
    if not text.startswith(prefix) or not text.endswith(" -->"):
        raise RuntimeError("Missing Jenkins result record")
    try:
        return json.loads(text[len(prefix):-4])
    except ValueError as exc:
        raise RuntimeError("Invalid Jenkins result record") from exc


def expand_groups(runs, parent, *, historical=False):
    """Keep per-check evidence for retries, linked to the owning group run."""
    rows = {}
    invalidated = set()
    owner = runs.get(parent)
    if not owner:
        raise ValueError("Waiting for the Jenkins controller Check")
    rows[parent] = owner
    for name, run in runs.items():
        if name == parent:
            continue
        if name not in GROUPS:
            raise RuntimeError("Unexpected Jenkins group")
        entries = record(run)
        if not isinstance(entries, list) or not entries:
            raise RuntimeError("Missing Jenkins group results")
        prefix = f"Jenkins / {GROUPS[name]} / "
        group_keys = []
        for entry in entries:
            if (not isinstance(entry, list) or len(entry) != 3 or not all(isinstance(v, str) for v in entry)
                    or not re.fullmatch("[a-z0-9][a-z0-9-]*", entry[0]) or entry[1] not in RESULTS
                    or not re.fullmatch(r"[a-zA-Z0-9_./,:() ·-]{1,400}", entry[2])):
                raise RuntimeError("Invalid Jenkins group result")
            check_id, result, note = entry
            key = prefix + check_id
            group_keys.append(key)
            if key in rows:
                raise RuntimeError("Duplicate Jenkins group result")
            if state(run) == "success" and result != "success":
                raise RuntimeError("Inconsistent Jenkins group result")
            # Keep live progress visible, but never inherit a provisional pass.
            # Completed groups can still contain successful siblings of a failure.
            if (result == "success" and run["status"] != "completed"
                    and (historical or state(owner) in TERMINAL_ERRORS)):
                result, note = "cancelled", "group result unconfirmed"
            rows[key] = dict(id=run["id"], result=result, note=note)
        # A group-level failure with no failing row cannot be repaired by
        # retrying a sibling. Invalidate older passes from this phase too.
        if state(run) in TERMINAL_ERRORS and all(rows[key]["result"] == "success" for key in group_keys):
            invalidated.add(prefix)
            for key in group_keys:
                rows[key].update(result="cancelled", note="group result unconfirmed")
        if state(owner) == "success" and state(run) != "success":
            # The final parent PATCH can become visible before the group PATCH.
            if run["status"] != "completed":
                raise ValueError("Waiting for the final Jenkins group update")
            raise RuntimeError("Unsuccessful Jenkins group")
    return rows, tuple(invalidated)


def snapshot(sha, request, slug, parent, *, through):
    # Re-run all jobs starts a new chain. Ignore all attempts before its Trigger.
    prefix, first = request.rsplit("-", 1)
    attempt_id = re.compile(re.escape(prefix) + "-([1-9][0-9]*)")
    attempts = {}
    for check in check_runs(sha):
        if check["head_sha"] != sha or (check.get("app") or {}).get("slug") != slug:
            continue
        match = attempt_id.fullmatch(check.get("external_id") or "")
        if not match or not int(first) <= int(match[1]) <= through:
            continue
        checks = attempts.setdefault(int(match[1]), {})
        name = check["name"]
        if name in checks and checks[name]["id"] != check["id"]:
            raise RuntimeError("Duplicate Jenkins check for this request")
        checks[name] = check
    merged = {}
    preflight_ok = False
    latest = max(attempts, default=None)
    for number in sorted(attempts):
        rows, invalidated = expand_groups(attempts[number], parent, historical=number != latest)
        owner = rows[parent]
        rows[parent] = owner = dict(owner, **controller_record(owner))
        # Only the controller that ran the latest static checks can confirm
        # Preflight. Downstream-only retries retain that decision.
        preflight = attempts[number].get("Jenkins / Preflight")
        if preflight:
            preflight_ok = state(preflight) == "success" and (
                state(owner) == "success" or owner["preflight"])
        # A new parent invalidates earlier failures and unfinished rows. Only
        # proven successes survive until a more recent result replaces them.
        merged = {name: row for name, row in merged.items()
                  if state(row) == "success" and not name.startswith(invalidated)}
        merged.update(rows)
    return merged, preflight_ok


def retry_failed(sha, request, scope, ids, *, preflight=False):
    """Re-submit only the missing public checks using the original immutable CI_REF."""
    build = os.environ["ORIGINAL_BUILD"]
    if not re.fullmatch("[1-9][0-9]*", build) or not ids:
        raise ValueError("Missing original Jenkins build or retry IDs")
    client = Jenkins(os.environ["JENKINS_JOB_URL"], os.environ["JENKINS_USER"], os.environ["JENKINS_API_TOKEN"])
    old = client.request(f"{client.url.path}/{build}/api/json?tree=building,actions[parameters[name,value]]")
    prefix = f"ci:{sha}:{request}:"
    params = jenkins_parameters(old)
    if old["building"] or not params or not (params.get("CI_REF") or "").startswith(prefix):
        raise ValueError("Original Jenkins build is still active or does not match")
    if params.get("TEST_SCOPE", "ci") != scope or params.get("CI_SOURCE", "github") != "github":
        raise ValueError("Unexpected Jenkins scope or source")
    current = f"gh-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
    existing = retry_exists(client, sha, request, current)
    selector = f"{build}.{request.split('-')[-1]}.{','.join(sorted(ids))}"
    ref = f"ci:{sha}:{current}:" + params["CI_REF"][len(prefix):] + ":retry=" + selector
    cancelled = Cancellation()
    previous = {sig: signal.signal(sig, cancelled.request) for sig in (signal.SIGINT, signal.SIGTERM)}
    retry = {"CI_REF": ref, "TEST_SCOPE": scope}
    try:
        if existing:
            print(f"Following existing Jenkins request {current}", flush=True)
            identity = client.recover_submission(retry, cancelled)
            submitted = client.wait_for_build(retry, cancelled, *identity)
        else:
            submitted = client.submit(retry, cancelled)
        client.follow_build(retry, cancelled, *submitted, retry_check=(sha, current, scope))
        if preflight:
            write_handoff(current)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    print("Retrying: " + ", ".join(sorted(ids)), flush=True)


def controller_record(parent):
    data = record(parent)
    if (not isinstance(data, dict) or type(data.get("preflight")) is not bool
            or type(data.get("heartbeat")) is not int or data["heartbeat"] <= 0):
        raise RuntimeError("Invalid Jenkins controller record")
    return {"preflight": data["preflight"], "heartbeat": data["heartbeat"]}


def state(check):
    if check and "result" in check:
        return check["result"]
    if not check or check["status"] == "queued":
        return "pending"
    if check["status"] != "completed":
        return "running"
    if check["conclusion"] in ("success", "cancelled", "timed_out"):
        return check["conclusion"]
    return "failure"


# Order also determines which result is shown on a collapsed group.
RESULTS = {
    "failure": ("❌", "failed"), "timed_out": ("⏱️", "timed out"),
    "cancelled": ("⚪", "cancelled"), "running": ("🔄", "running"),
    "pending": ("⏳", "pending"), "success": ("✅", "passed"),
}


# Display-only labels. Never accept these as results or change retry selection.
DISPLAY = {**RESULTS, "blocked": ("⏭️", "blocked by Preflight"), "unknown": ("❔", "unconfirmed")}


def display_states(parent, groups, checks):
    owner = checks.get(parent)
    finished = state(owner) in TERMINAL_ERRORS | {"success"}
    blocked = (finished and not owner.get("preflight") and
               any(state(checks.get(key)) in TERMINAL_ERRORS for key in groups.get("Preflight", {})))
    for phase, names in groups.items():
        states = {key: state(checks.get(key)) for key in names}
        if finished:
            phase_blocked = blocked and phase != "Preflight" and names.keys().isdisjoint(checks)
            for key, result in states.items():
                if result in ("pending", "running"):
                    states[key] = "blocked" if phase_blocked else "unknown"
        yield phase, states


def group_status(phase, states):
    counts = Counter(states)
    icon = next(icon for key, (icon, _) in DISPLAY.items() if counts[key])
    parts = [f"{icon} {phase}"]
    if not counts["blocked"]:
        parts.append(f"{counts['success']}/{sum(counts.values())} passed")
    parts.extend(f"{counts[key]} {label}" for key, (_, label) in DISPLAY.items()
                 if counts[key] and key != "success")
    return " · ".join(parts)


def summary(sha, parent, groups, checks, reason):
    details = []
    failures = []
    totals = Counter()
    for phase, states in display_states(parent, groups, checks):
        names = groups[phase]
        totals.update(states.values())
        heading = group_status(phase, states.values())
        details.extend(["", f"<details><summary>{heading}</summary>", ""])
        for name, title in names.items():
            check = checks.get(name)
            icon, result = DISPLAY[states[name]]
            label = f"[{title}]({REPO}/runs/{int(check['id'])})" if check else title
            note = f" · `{check['note']}`" if check and check.get("note") else ""
            if states[name] in ("failure", "timed_out"):
                failures.append(f"- {icon} {phase} · {label} · {result}{note}")
            details.append(f"- {icon} {label} · {result}{note}")
        details.extend(["", "</details>"])
    icon = "✅" if reason == "Passed" else "❌"
    lines = [f"## {icon} Jenkins CI · {totals['success']}/{sum(totals.values())} passed",
             "", f"[{sha[:8]}]({REPO}/commit/{sha}/checks) · {reason}"]
    if failures:
        lines.extend(["", *failures])
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
        print("\n".join(lines + details), file=out)


def write_handoff(value):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print("handoff=" + value, file=out)


def selected_groups(plan):
    if not plan or not isinstance(plan, dict) or not plan.keys() <= PHASES.keys():
        raise ValueError("Invalid Jenkins plan")
    groups = {}
    for phase, label in PHASES.items():
        if phase in plan:
            ids = [entry["id"] for entry in plan[phase]]
            if not ids or len(set(ids)) != len(ids) or any(not re.fullmatch("[a-z0-9][a-z0-9-]*", i) for i in ids):
                raise ValueError("Invalid Jenkins checks")
            groups[label] = {
                f"Jenkins / {phase} / {entry['id']}": public_check_name(entry.get("name"), entry["id"])
                for entry in plan[phase]
            }
    return groups


def show_progress(parent, groups, checks, previous):
    status = state(checks.get(parent))
    if previous.get(parent) != status:
        print(f"{parent} · {RESULTS[status][1]}", flush=True)
        previous[parent] = status
    for label, states in display_states(parent, groups, checks):
        names = groups[label]
        if previous.get(label) == states:
            continue
        print(group_status(label, states.values()), flush=True)
        for name, result in states.items():
            if result in ("failure", "timed_out") and previous.get(label, {}).get(name) != result:
                print(f"  {names[name]} · {RESULTS[result][1]} · {checks[name]['note']} · {REPO}/runs/{int(checks[name]['id'])}",
                      flush=True)
        previous[label] = states


TERMINAL_ERRORS = {"failure", "cancelled", "timed_out"}


def preflight_decision(status, checks, static, confirmed, preflight):
    # A downstream failure does not revoke an already confirmed Preflight.
    if not static or any(state(checks.get(name)) != "success" for name in static):
        return None
    if not confirmed and status not in ("running", "pending"):
        return "Preflight job not confirmed. Re-run all jobs."
    if preflight and status not in ("pending", "cancelled", "timed_out") and confirmed:
        return "Passed"
    # The caller retries an older interruption but stops on the current one.
    return None


def main(*, preflight=False, handoff=False):
    sha, request, slug = (os.environ[key] for key in ("TEST_SHA", "REQUEST_ID", "JENKINS_APP_SLUG"))
    if not slug or not re.fullmatch("[a-f0-9]{40}", sha) or not re.fullmatch("gh-[1-9][0-9]*-[1-9][0-9]*", request):
        raise ValueError("Missing or invalid Jenkins handoff")
    scope = os.getenv("TEST_SELECTION", "ci")
    if not re.fullmatch("[a-z0-9-]+", scope):
        raise ValueError("Invalid scope")
    parent = "Jenkins / " + ("CI" if scope == "ci" else scope)
    groups = selected_groups(json.loads(os.environ["SELECTED"]))
    expected = {parent, *(name for names in groups.values() for name in names)}
    if preflight:
        if "Preflight" not in groups:
            print("No delegated Preflight checks")
            return 0
        groups = {"Preflight": groups["Preflight"]}
    _, run, first = request.split("-")
    attempt = int(os.getenv("GITHUB_RUN_ATTEMPT", first))
    if os.getenv("GITHUB_RUN_ID", run) != run or attempt < int(first):
        raise ValueError("Handoff does not belong to this workflow")
    current = f"gh-{run}-{attempt}"
    # Do not re-submit while Checks are being indexed.
    submitted = time.monotonic() if os.getenv("RETRY_HANDOFF") == current else None
    checks = {}
    errors = 0
    settling = False
    started = time.monotonic()
    deadline = started + 255 * 60
    previous = {}
    reason = "Timed out"
    while time.monotonic() < deadline:
        try:
            checks, preflight_ok = snapshot(sha, request, slug, parent, through=attempt)
        except (OSError, ValueError, http.client.HTTPException):
            errors += 1
            if errors >= 4:
                reason = "GitHub Checks unavailable"
                break
            print("Retrying GitHub Checks", flush=True)
        except RuntimeError as exc:
            reason = str(exc)
            break
        else:
            errors = 0
            status = state(checks.get(parent))
            show_progress(parent, groups, checks, previous)
            if checks.keys() - expected:
                reason = "Unexpected check"
                break
            source = checks.get(parent, {}).get("external_id")
            if submitted is not None and source != current:
                if time.monotonic() - submitted > 12 * 60:
                    reason = "Retry parent did not register. Check Jenkins or re-run all jobs."
                    break
                # Never submit twice while GitHub is still indexing the new parent.
                time.sleep(10)
                continue
            if not source and time.monotonic() - started > 12 * 60:
                reason = "Missing Jenkins controller Check. Verify the build before re-running all jobs."
                break
            if handoff and source == current and current != request and status == "running":
                write_handoff(current)
                print("Retry registered. The hosted gate will verify the results.")
                return 0
            if status == "running" and time.time() - checks[parent]["heartbeat"] > 600:
                reason = "Jenkins stopped updating Checks. Verify the build before re-running all jobs."
                break
            static = groups.get("Preflight")
            decision = preflight_decision(status, checks, static, preflight_ok, preflight)
            if decision:
                reason = decision
                break
            if status in TERMINAL_ERRORS and source != current:
                pending = {name.split(" / ")[-1] for name in expected - {parent}
                           if state(checks.get(name)) != "success"}
                if pending:
                    try:
                        retry_failed(sha, request, scope, pending, preflight=preflight)
                    except RetryBusy as exc:
                        reason = str(exc)
                        break
                    except (OSError, http.client.HTTPException, ValueError, RuntimeError, KeyError):
                        reason = "Jenkins retry could not be confirmed. Check Jenkins before retrying."
                        break
                    submitted = time.monotonic()
                    settling = False
                    time.sleep(10)
                    continue
            states = {state(checks.get(name)) for name in (static if preflight else expected)}
            if preflight and states & TERMINAL_ERRORS:
                reason = "Preflight failed"
                break
            if status in TERMINAL_ERRORS:
                reason = "Jenkins " + status
                break
            if status == "success":
                if states == {"success"}:
                    reason = "Passed"
                    break
                if states & TERMINAL_ERRORS or settling:
                    reason = "Failed or incomplete checks"
                    break
                # Allow one API refresh after the controller finishes.
                settling = True
        time.sleep(30)
    if handoff and reason == "Passed":
        write_handoff("verified")
    summary(sha, parent, groups, checks, reason)
    print(reason)
    return 0 if reason == "Passed" else 1


if __name__ == "__main__":
    sys.exit(main(preflight=sys.argv[1:] == ["--preflight"], handoff=sys.argv[1:] == ["--monitor"]))
