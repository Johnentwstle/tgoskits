"""Inspect or reconcile TGOSKits Pipeline jobs without replacing existing jobs."""

import argparse
import base64
import getpass
import hashlib
import http.client
import json
import os
from functools import lru_cache
from pathlib import Path
import posixpath
import re
import subprocess
import time
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree as ET

from planning.layout import AGENTS, HOSTS, IMAGE_REPOS, MAINTENANCE, PROJECTS, TEST_JOBS, valid_image_reference

ROOT = Path(__file__).resolve().parents[2]
REPO = "https://github.com/rcore-os/tgoskits.git"
ATOM_REPO = "https://gitcode.com/rcore-os/tgoskits.git"
# Only SCM-backed system jobs and publication checks need a branch.
BRANCH = os.getenv("TGOSKITS_BRANCH") or subprocess.run(
    ["git", "branch", "--show-current"], cwd=ROOT, capture_output=True, text=True,
).stdout.strip()
if BRANCH and (not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./-]*", BRANCH)
               or subprocess.run(["git", "check-ref-format", "refs/heads/" + BRANCH]).returncode):
    raise ValueError("Invalid TGOSKITS_BRANCH")
BOOTSTRAP = "scripts/jenkins/pipelines/bootstrap.groovy"
BASE = "/job/TGOSKits/"
FOLDER = "com.cloudbees.hudson.plugins.folder.Folder"
# Reconcile folders first, then gate all test jobs on the host audit.
ATOM_TRIGGERS = ("atomgit-dispatch", "atomgit-poll")
ATOM_JOBS = tuple("TGOSKits/System/tgoskits-" + role for role in ATOM_TRIGGERS)
SHARED = {"ci", *(path.split("tgoskits-")[-1] for path in PROJECTS.values())}
NIGHTLY = {"starry-apps", "axvisor-nightly", "benchmarks"}
INLINE = SHARED | NIGHTLY
JOBS = {path.split("tgoskits-")[-1]: "/job/" + path.replace("/", "/job/") + "/"
        for path in (MAINTENANCE, *TEST_JOBS)}
CRON = {"ci": "0 0", "starry-apps": "0 2", "axvisor-nightly": "20 3",
        "benchmarks": "40 5", "maintenance": "0 10"}
REGISTER = "register:"
REQUIRED_PLUGINS = {
    "credentials-binding", "github-branch-source", "http_request", "pipeline-utility-steps",
    "cloudbees-folder", "copyartifact", "git", "junit", "pipeline-build-step",
    "pipeline-stage-step", "workflow-basic-steps", "workflow-cps", "workflow-durable-task-step",
    "workflow-job", "workflow-multibranch", "workflow-scm-step",
}


def preflight(client, *, maintenance=False):
    plugins = client.state("/pluginManager/", "plugins[shortName,active]")["plugins"]
    missing = REQUIRED_PLUGINS - {p["shortName"] for p in plugins if p.get("active") is True}
    blockers = ["Missing or inactive plugins: " + ", ".join(sorted(missing))] if missing else []
    warnings = []
    fields = "computer[displayName,offline,numExecutors,assignedLabels[name]]"
    nodes = {item["displayName"]: item for item in client.state("/computer/", fields)["computer"]}
    unavailable = blockers if maintenance else warnings
    available = set()
    for name in AGENTS:
        node = nodes.get(name)
        if not node:
            unavailable.append(f"{name}: agent missing")
            continue
        online = node.get("offline") is False
        linux = any(label["name"] == "linux" for label in node.get("assignedLabels", []))
        executors = node.get("numExecutors")
        if not online:
            unavailable.append(f"{name}: offline")
        if not linux:
            unavailable.append(f"{name}: missing linux label")
        if type(executors) is not int or executors < 1:
            unavailable.append(f"{name}: no usable executors")
        elif online and linux:
            available.add(name)
        if executors != 4:
            warnings.append(f"{name}: expected 4 executors, found {executors}")
    if not maintenance and not available:
        blockers.append("No configured linux agent is online with at least one executor")
    return blockers, warnings


def parameters(role):
    if role == "maintenance":
        return {}
    string = ("String", [])
    result = dict(CI_REF=string)
    if role in SHARED:
        result.update(CI_SOURCE=("Choice", ["github", "atomgit"]),
                      TEST_SCOPE=("Choice", ["ci", "cargo", "qemu-standard", "qemu",
                                             "sg2002", "visionfive2"]))
        if role != "ci":
            result.update(CHECK_ID=string, PARENT_BUILD=string)
    if role == "starry-apps":
        result.update(APPS=string, ARCHES=string, RUN_CLIPPY_ALL=("Boolean", []))
    return result


def schedule(role, enabled):
    if role == "atomgit-poll":
        return "TZ=Asia/Shanghai\nH/2 * * * *" if os.getenv("TGOSKITS_ATOMGIT_POLL") == "true" else ""
    return "TZ=Asia/Shanghai\n" + CRON[role] + " * * *" if enabled and role in CRON else ""


def definition(role):
    xml = ET.fromstring(scm_definition(role))
    if role in INLINE:
        xml.find("description").text = "TGOSKits CI"
        entry = xml.find("definition")
        entry.clear()
        entry.set("class", "org.jenkinsci.plugins.workflow.cps.CpsFlowDefinition")
        bootstrap = (ROOT / BOOTSTRAP).read_text()
        ET.SubElement(entry, "script").text = bootstrap
        ET.SubElement(entry, "sandbox").text = "true"
    return ET.tostring(xml, encoding="unicode")


def scm_definition(role):
    if not role:
        return f"<{FOLDER}><properties/></{FOLDER}>"
    repo = ATOM_REPO if role.startswith("atomgit-") else REPO
    script = "system/maintenance" if role == "maintenance" else "pipeline"
    if role in ATOM_TRIGGERS:
        script = "system/atomgit"
    return f"""<flow-definition><description>TGOSKits CI {BRANCH}</description><properties/>
<definition class="org.jenkinsci.plugins.workflow.cps.CpsScmFlowDefinition">
<scm class="hudson.plugins.git.GitSCM"><configVersion>2</configVersion>
<userRemoteConfigs><hudson.plugins.git.UserRemoteConfig><url>{repo}</url></hudson.plugins.git.UserRemoteConfig></userRemoteConfigs>
<branches><hudson.plugins.git.BranchSpec><name>*/{BRANCH}</name></hudson.plugins.git.BranchSpec></branches>
<extensions/></scm><scriptPath>scripts/jenkins/pipelines/{script}.groovy</scriptPath>
<lightweight>true</lightweight></definition><triggers/><disabled>false</disabled></flow-definition>"""


def policies_match(xml, role):
    rotation = xml.find("./properties/jenkins.model.BuildDiscarderProperty/strategy")
    if (rotation is None or rotation.get("class") not in ("hudson.tasks.LogRotator", "logRotator")
            or rotation.findtext("daysToKeep") != "14" or rotation.findtext("numToKeep") != "30"
            or rotation.findtext("artifactDaysToKeep", "-1") != "-1"
            or rotation.findtext("artifactNumToKeep") != ("30" if role == "ci" else "10")
            or rotation.findtext("removeLastBuild", "false") != "false"):
        return False
    serial = xml.find("./properties/org.jenkinsci.plugins.workflow.job.properties.DisableConcurrentBuildsJobProperty")
    exclusive = role in ATOM_TRIGGERS or role in ("starry-apps", "axvisor-nightly", "benchmarks", "maintenance")
    if (serial is not None) != exclusive:
        return False
    abort = "true" if role == "atomgit-dispatch" else "false"
    if serial is not None and serial.findtext("abortPrevious", "false") != abort:
        return False
    permissions = xml.findall("./properties/hudson.plugins.copyartifact.CopyArtifactPermissionProperty")
    if role in ("preflight", "maintenance"):
        expected = ["../Common/tgoskits-ci" if role == "maintenance" else "tgoskits-ci"]
    elif role == "ci":
        expected = sorted(posixpath.relpath(project, "TGOSKits/Common") for project in PROJECTS.values())
    else:
        return not permissions
    return len(permissions) == 1 and sorted(
        n.text or "" for n in permissions[0].findall("./projectNameList/string")
    ) == expected


def inspect_scm(xml, role):
    expected = ET.fromstring(scm_definition(role))
    if xml.tag != expected.tag:
        raise ValueError("Unmanaged item type")
    if not role:
        return
    paths = ("definition/scriptPath", "definition/scm/userRemoteConfigs/*/url",
             "definition/scm/branches/*/name")
    if (xml.findtext("disabled") == "true"
            or any([n.text for n in xml.findall(key)] != [n.text for n in expected.findall(key)]
                   for key in paths)
            or any(xml.find(key) is None or xml.find(key).get("class") != expected.find(key).get("class")
                   for key in ("definition", "definition/scm"))):
        raise ValueError(f"Unmanaged SCM, script or disabled job: {role}")
    # Parameter refresh cannot change the SCM configuration.
    remotes = xml.findall("definition/scm/userRemoteConfigs/*")
    if len(remotes) != 1 or remotes[0].findtext("name", "").strip() not in ("", "origin"):
        raise ValueError(f"Expected a single SCM remote named origin: {role}")
    refspec = remotes[0].findtext("refspec", "").strip()
    if refspec and refspec.removeprefix("+") != "refs/heads/*:refs/remotes/origin/*":
        raise ValueError(f"Expected the default SCM refspec or +refs/heads/*:refs/remotes/origin/*: {role}")


def inspect_job(xml, role, enabled):
    if role not in INLINE:
        inspect_scm(xml, role)
        if not role:
            return False, False
    else:
        expected = ET.fromstring(definition(role)).find("definition")
        entry = xml.find("definition")
        if (xml.tag != "flow-definition" or xml.findtext("disabled") == "true" or entry is None
                or entry.get("class") != expected.get("class") or entry.findtext("sandbox") != "true"
                or entry.findtext("script", "").strip() != expected.findtext("script").strip()):
            raise ValueError(f"Unmanaged bootstrap or disabled job: {role}")
    fields = {}
    defaults_ok = True
    for field in xml.findall("./properties/hudson.model.ParametersDefinitionProperty/parameterDefinitions/*"):
        name = field.findtext("name")
        if name in fields:
            raise ValueError(f"Duplicate Jenkins parameter {name} in {role}")
        # Registration must deliver the literal sentinel to the existing job.
        if name == "CI_REF" and field.tag != "hudson.model.StringParameterDefinition":
            raise ValueError(f"Expected a Jenkins string parameter for CI_REF in {role}")
        kind = field.tag.split(".")[-1].removesuffix("ParameterDefinition")
        fields[name] = kind, [item.text for item in field.findall("./choices//string")]
        if kind in ("String", "Boolean"):
            defaults_ok &= (field.findtext("defaultValue") or "") == ("false" if kind == "Boolean" else "")
    timers = []
    for trigger in xml.findall("./triggers/*") + xml.findall("./properties/*/triggers/*"):
        if trigger.tag != "hudson.triggers.TimerTrigger":
            raise ValueError(f"Unmanaged trigger {trigger.tag} in {role}. Review it before deployment.")
        timers.append(trigger.findtext("spec"))
    cron = schedule(role, enabled)
    drift = (fields != parameters(role) or not defaults_ok or timers != ([cron] if cron else [])
             or not policies_match(xml, role))
    if fields and "CI_REF" not in fields and "EXPECTED_SHA" not in fields:
        raise ValueError("Unexpected job parameters, cannot safely request registration")
    return drift, bool(fields)


def audit_matches(client, build, revision):
    """Read the reports of one concrete build, never a moving lastBuild alias."""
    # A failed registration can request diagnostics without verifying a revision.
    valid = revision is not None
    missing = []
    host_checks = set()
    daemons = {}
    images = {}
    for node in AGENTS:
        path = f"{build}artifact/health-{node}.json"
        try:
            code, data, _ = client.request(path, statuses=(200, 404))
        except (OSError, ValueError, http.client.HTTPException) as exc:
            if revision is not None:
                raise
            print(f"Audit report unavailable for {node}: {type(exc).__name__}")
            continue
        if code == 404:
            missing.append(node)
            continue
        try:
            report = json.loads(data)
        except ValueError:
            print("Invalid audit report", path)
            valid = False
            continue
        if (not isinstance(report, dict) or report.get("node") != node
                or (revision is not None and report.get("audit_sha") != revision)):
            print(f"Audit report {path} does not confirm {node} at {revision}")
            valid = False
            continue
        if revision is not None:
            if report.get("git_pending", False) is not False:
                print(f"Unfinished Git maintenance in audit report {path}")
                valid = False
            if type(report.get("kvm_api")) is not int or report["kvm_api"] != 12:
                print(f"Missing or invalid KVM API version in audit report {path}")
                valid = False
            if report.get("standard") == report.get("lvz"):
                print(f"Standard and LVZ images resolve to the same ID in {path}")
                valid = False
            for key, repository in IMAGE_REPOS.items():
                ref = report.get(key + "_reference")
                if not valid_image_reference(repository, ref):
                    print(f"Invalid {key} image reference in audit report {path}")
                    valid = False
                image = report.get(key)
                if not isinstance(image, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
                    print(f"Invalid {key} image ID in audit report {path}")
                    valid = False
                elif key not in images:
                    images[key] = ((ref, image), node)
                elif images[key][0] != (ref, image):
                    print(f"Different {key} images or references on {images[key][1]} and {node}")
                    valid = False
            daemon = report.get("docker_daemon")
            if isinstance(daemon, str) and re.fullmatch(r"[0-9a-f]{12}", daemon):
                daemons[node] = daemon
            else:
                print(f"Invalid Docker daemon identifier in audit report {path}")
                valid = False
            if type(report.get("host_check")) is not bool:
                print(f"Invalid host_check in audit report {path}")
                valid = False
            elif report["host_check"]:
                host_checks.add(node)
                for key in IMAGE_REPOS:
                    version = report.get(key + "_qemu")
                    if not isinstance(version, str) or not version.strip():
                        print(f"Missing {key} QEMU probe in {path}")
                        valid = False
                if report.get("reference") != revision:
                    print(f"Git reference on {node} does not confirm {revision}")
                    valid = False
        for field, level in (("blockers", "ERROR"), ("warnings", "WARNING")):
            issues = report.get(field)
            if not isinstance(issues, list) or not all(isinstance(item, str) for item in issues):
                print(f"Invalid {field} in audit report {path}")
                valid = False
                continue
            for issue in issues:
                print(f"{level} {node}: {issue}")
            if field == "blockers" and issues:
                valid = False
    if missing:
        print(f"Missing audit reports for {build}: {', '.join(missing)}")
    if revision is not None:
        owners = {}
        for host, pool in HOSTS.items():
            ids = {daemons[node] for node in pool if node in daemons}
            if len(ids) > 1:
                print(f"{host}: agents use different Docker daemons")
                valid = False
            for daemon in ids:
                if daemon in owners:
                    print(f"{host} and {owners[daemon]} share a Docker daemon")
                    valid = False
                owners[daemon] = host
            count = len(host_checks.intersection(pool))
            if count != 1:
                print(f"{host}: expected one host audit, found {count}")
                valid = False
    return valid and not missing


@lru_cache(maxsize=1)
def bootstrap_history(root, branch):
    """Match only versions shipped on the checked-out first-parent history."""
    def git(*args):
        return subprocess.check_output(["git", "--no-replace-objects", *args],
                                       cwd=root, text=True, timeout=15)

    revisions = git("log", "--first-parent", "--no-renames", "--diff-filter=AM",
                    "--format=%H", "HEAD", "--", BOOTSTRAP)
    return frozenset(git("show", f"{sha}:{BOOTSTRAP}").replace("@CONTROL_BRANCH@", branch).strip()
                     for sha in revisions.splitlines())


# Squashing the two integration branches removes these published scripts from Git history.
PUBLISHED_BOOTSTRAPS = {
    "91f00adbbde97ca3b1b9543f2c83fdde86f37dd29a25f3ee940e758346c4c73f",  # 356cc2ede / 056bef996
    "02169634921c3a88fb17a0e4f19ba3741fc2e336c9bbfc9e42b499cfeb804d27",  # pre-Checks bootstrap
    "a4ba0fb812cbfaac50e29fb5becdd2390b367c2aa5bba47bbd3f0d585cc498a7",  # 106095564 / 333a19403
    "37b51f3d891556aaf28a3f188f90ca838d411d51d8105720376afffa218e0a9e",  # a29a81463
    "58691a23e75728956132bd58df74ecffe90736e3b0e9fb352a651db96badb215",  # 9115a3d0c
    "a0f9aa1764948b7c28e8ae6227097fb809c117621832f7f089331fdc95d251e7",  # 02b0a51a5
    "d67616c0c540542f3164926baa6a220848cc8ef87c0eac2bec2cc28a75713f87",  # 6ea0814e5
    "a25b41cfecca8fe4406efd242fb6a4f0d3fa94a719cce23da5d837f805b30b8f",  # d05839b06 / 4ec8b7036
}


def inline_upgrade(xml, role):
    if role not in INLINE:
        return None
    scripts = xml.findall("definition/script")
    if len(xml.findall("definition")) != 1 or len(scripts) > 1:
        raise ValueError(f"Unmanaged bootstrap: {role}")
    script = scripts[0] if scripts else None
    target = ET.fromstring(definition(role)).findtext("definition/script")
    current = (script.text or "").strip() if script is not None else ""
    if current == target.strip():
        return None
    before = ET.tostring(xml, encoding="utf-8")
    if b"********" in before:
        raise ValueError(f"Redacted job: {role}")
    updated = ET.fromstring(before)
    if script is None and role in NIGHTLY:
        inspect_scm(xml, role)
        if (xml.findall("definition/scm/extensions/*")
                or xml.findtext("definition/scm/userRemoteConfigs/*/credentialsId", "").strip()
                or xml.findtext("definition/lightweight") != "true"):
            raise ValueError(f"Unmanaged nightly SCM: {role}")
        updated.remove(updated.find("definition"))
        updated.append(ET.fromstring(definition(role)).find("definition"))
        return updated
    if not current or (hashlib.sha256(current.encode()).hexdigest() not in PUBLISHED_BOOTSTRAPS
                       and current not in bootstrap_history(ROOT, BRANCH)):
        raise ValueError(f"Unmanaged bootstrap: {role}. Check local Git history and Jenkins customizations.")
    updated.find("definition/script").text = target
    return updated


def seed_registration(xml, role):
    # Jenkins ignores undeclared parameters on the first registration build.
    props = xml.find("properties")
    prop = props.find("hudson.model.ParametersDefinitionProperty")
    if prop is None:
        prop = ET.SubElement(props, "hudson.model.ParametersDefinitionProperty")
        ET.SubElement(prop, "parameterDefinitions")
    fields = prop.find("parameterDefinitions")
    if fields is None:
        raise ValueError(f"Missing parameter definitions: {role}")
    if fields.find("*[name='CI_REF']") is not None:
        return False
    field = ET.SubElement(fields, "hudson.model.StringParameterDefinition")
    ET.SubElement(field, "name").text = "CI_REF"
    ET.SubElement(field, "defaultValue")
    return True


def job_busy(client, path):
    state = client.state(path, "inQueue,builds[building]")
    return state["inQueue"] or any(build["building"] for build in state["builds"])


def sync(client, path, role, enabled, *, apply, revision=None):
    if role == "maintenance" and not re.fullmatch("[0-9a-f]{40}", revision or ""):
        raise ValueError("Missing or invalid target audit revision")
    xml = client.config(path)
    create = xml is None
    if create:
        if not apply:
            return "create"
        client.create(path, definition(role))
        xml = client.config(path)
        if xml is None:
            raise ValueError("Created item unavailable: " + path)
    upgrade = inline_upgrade(xml, role)
    drift, registered = inspect_job(xml if upgrade is None else upgrade, role, enabled)
    if role and role != "maintenance" and revision and drift:
        candidate = upgrade if upgrade is not None else ET.fromstring(ET.tostring(xml))
        if seed_registration(candidate, role):
            if b"********" in ET.tostring(candidate):
                raise ValueError(f"Redacted job: {role}")
            upgrade = candidate
    if upgrade is not None:
        if apply:
            if job_busy(client, path):
                raise ValueError("Job busy: " + path)
            latest = client.config(path)
            if latest is None or ET.tostring(latest) != ET.tostring(xml):
                raise ValueError("Job changed during upgrade: " + path)
            client.request(path + "config.xml", ET.tostring(upgrade, encoding="utf-8"), xml=True)
            current = client.config(path)
            if current is None:
                raise ValueError("Cannot verify updated job: " + path)
            drift, registered = inspect_job(current, role, enabled)
        if not apply or not drift:
            return "upgrade"
    action = "create" if create else "refresh" if drift else "unchanged"
    if role == "maintenance" and not create:
        state = client.state(path, "inQueue,lastBuild[number,building,result,timestamp]")
        last = state.get("lastBuild") or {}
        if state["inQueue"] or last.get("building"):
            if apply:
                raise ValueError("Maintenance already queued or running")
            return "busy"
        number = last.get("number")
        if action == "unchanged":
            build = f"{path}{number}/" if type(number) is int and number > 0 else None
            timestamp = last.get("timestamp")
            fresh = type(timestamp) is int and 0 <= int(time.time() * 1000) - timestamp < 86_400_000
            if not build or last.get("result") != "SUCCESS" or not fresh:
                action = "recheck"
                if build and not apply and last.get("result") in ("UNSTABLE", "FAILURE"):
                    audit_matches(client, build, None)
            elif not audit_matches(client, build, revision):
                action = "recheck"
    if apply and role and action != "unchanged":
        if role in INLINE and revision:
            build = client.register(path, registered, False, control=revision)
        else:
            build = client.register(path, registered, role == "maintenance")
        if role == "maintenance" and not audit_matches(client, build, revision):
            raise ValueError(f"Cannot confirm clean audit for audit_sha={revision} at {build}. Check reports and branch head.")
        current = client.config(path)
        if current is None or inspect_job(current, role, enabled)[0]:
            raise ValueError(f"Configuration drift after refresh: {path}. Check job properties, TGOSKITS_SCHEDULES and TGOSKITS_ATOMGIT_POLL.")
    return action


class Jenkins:
    def __init__(self, url, user, token):
        self.url = urlsplit(url.rstrip("/"))
        if (not self.url.hostname or self.url.username is not None or self.url.query or self.url.fragment
                or not (self.url.scheme == "https" or self.url.scheme == "http"
                        and self.url.hostname in ("127.0.0.1", "::1", "localhost"))):
            raise ValueError("Use HTTPS or a loopback Jenkins tunnel")
        self.auth = "Basic " + base64.b64encode(f"{user}:{token}".encode()).decode()

    def request(self, path, data=None, *, statuses=(200,), xml=False):
        cls = http.client.HTTPSConnection if self.url.scheme == "https" else http.client.HTTPConnection
        conn = cls(self.url.hostname, self.url.port, timeout=15)
        try:
            content = "application/xml" if xml else "application/x-www-form-urlencoded"
            conn.request("POST" if data is not None else "GET", self.url.path + path, data,
                         {"Authorization": self.auth, "Content-Type": content})
            result = conn.getresponse()
            if result.status not in statuses:
                raise ValueError(f"{path}: HTTP {result.status}")
            return result.status, result.read(), result.getheader("Location", "")
        finally:
            conn.close()

    def state(self, path, tree):
        return json.loads(self.request(path + "api/json?" + urlencode({"tree": tree}))[1])

    def config(self, path):
        code, data, _ = self.request(path + "config.xml", statuses=(200, 404))
        return ET.fromstring(data) if code == 200 else None

    def create(self, path, text):
        parent, name = path.rstrip("/").rsplit("job/", 1)
        self.request(parent + "createItem?name=" + name, text.encode(), statuses=(200, 201, 302), xml=True)

    def register(self, path, registered, maintenance, *, control=None):
        if job_busy(self, path):
            raise ValueError("Job busy: " + path)
        endpoint = "buildWithParameters" if registered else "build"
        if control and not registered:
            raise ValueError("Missing registration parameters: " + path)
        fields = {"CI_REF": REGISTER + (control or "")} if registered else {}
        data = urlencode(fields)
        location = self.request(path + endpoint + "?delay=0sec", data, statuses=(201,))[2]
        match = re.fullmatch(re.escape(self.url.path) + r"/queue/item/([0-9]+)/?", urlsplit(location).path)
        if not match:
            raise ValueError("Cannot verify registration queue item")
        queue = int(match[1])
        build = None
        # A manual audit may use three consecutive ten-minute budgets for
        # retrieval, host maintenance and the remaining per-agent probes.
        deadline = time.monotonic() + (1900 if maintenance else 1300)
        while time.monotonic() < deadline:
            time.sleep(2)
            if build is None:
                item = self.state(f"/queue/item/{queue}/", "cancelled,executable[number]")
                if item.get("cancelled"):
                    raise ValueError("Registration cancelled")
                if not item.get("executable"):
                    continue
                build = path + str(int(item["executable"]["number"])) + "/"
            status = self.state(build, "queueId,building,result")
            if status["queueId"] != queue:
                raise ValueError("Unrelated registration build")
            if status["building"] or not status.get("result"):
                continue
            if status["result"] != ("SUCCESS" if maintenance else "NOT_BUILT"):
                if maintenance:
                    audit_matches(self, build, None)
                raise ValueError("Check " + build + "console")
            return build
        raise ValueError(f"Registration unconfirmed for queue {queue}, inspect Jenkins before retrying")


def target_revision(*, deploy, repo=REPO):
    def git(*args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("JENKINS_")}
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True, env=env, timeout=60).strip()
    if not BRANCH:
        raise ValueError("Check out a deployment branch or set TGOSKITS_BRANCH")
    if deploy:
        current = git("branch", "--show-current")
        if current != BRANCH:
            raise ValueError(f"当前分支为 {current or 'detached HEAD'}，请切换到部署分支 {BRANCH}")
        if git("status", "--porcelain", "--", "scripts/jenkins"):
            raise ValueError(f"scripts/jenkins/ 有未提交的改动，请先提交并推送到 {BRANCH} 再部署")
    ref = "refs/heads/" + BRANCH
    remote = git("ls-remote", repo, ref).split()
    if len(remote) != 2 or remote[1] != ref or not re.fullmatch("[0-9a-f]{40}", remote[0]):
        raise ValueError("Cannot determine published revision of " + BRANCH)
    if deploy and remote[0] != (head := git("rev-parse", "HEAD")):
        raise ValueError(f"{BRANCH} 本地提交 {head[:12]} 与远端提交 {remote[0][:12]} 不一致，请同步后再部署")
    return remote[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="read remote configuration only")
    mode.add_argument("--deploy", action="store_true", help="apply and verify changes")
    mode.add_argument("--plan", action="store_true", help="offline preview (default)")
    parser.add_argument("--schedules", choices=("on", "off"), default="on" if
                        os.getenv("TGOSKITS_SCHEDULES") == "true" else "off")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--shared", action="store_true", help="manage only the six shared daily jobs")
    scope.add_argument("--atomgit", action="store_true", help="manage only the AtomGit poller and dispatcher")
    args = parser.parse_args()
    jobs = {role: path for role, path in JOBS.items() if not args.shared or role in SHARED}
    if args.atomgit:
        jobs = {role: BASE + "job/System/job/tgoskits-" + role + "/" for role in ATOM_TRIGGERS}
    enabled = args.schedules == "on"
    items = {BASE: None, **{path.rsplit("job/", 1)[0]: None for path in jobs.values()},
             **{path: role for role, path in jobs.items()}}
    if not (args.deploy or args.check):
        print("System jobs branch:", BRANCH)
        for path, role in items.items():
            print(path, ", ".join(parameters(role)) if role else "", schedule(role, enabled) if role else "")
        return
    revision = target_revision(deploy=args.deploy, repo=ATOM_REPO if args.atomgit else REPO)
    print(f"Target {BRANCH} revision: {revision}")
    url = os.getenv("JENKINS_URL")
    if not url:
        raise ValueError("Set JENKINS_URL to an HTTPS controller or an active loopback SSH tunnel")
    user = os.getenv("JENKINS_USER") or input("Jenkins 用户名 ")
    token = os.getenv("JENKINS_API_TOKEN") or getpass.getpass("Jenkins API token ")
    if not user or not token:
        raise ValueError("Missing Jenkins credentials")
    client = Jenkins(url, user, token)
    if not client.state("/whoAmI/", "authenticated,anonymous").get("authenticated"):
        raise ValueError("Jenkins authentication failed")
    if args.atomgit and os.getenv("TGOSKITS_ATOMGIT_POLL") == "true":
        for role in sorted(SHARED):
            xml = client.config(JOBS[role])
            if (xml is None
                    or inspect_job(xml, role, bool(xml.findall(".//hudson.triggers.TimerTrigger")))[0]):
                raise ValueError(f"Deploy shared pipeline before enabling AtomGit: {role}")
    pending = []
    existing = {}
    audit_action = "unchanged"
    for path, role in items.items():
        action = sync(client, path, role, enabled, apply=False, revision=revision)
        print(action, path)
        if role and action != "create":
            existing[path] = action
        if action != "unchanged":
            pending.append((path, role))
        if role == "maintenance":
            audit_action = action
    blockers, warnings = preflight(client, maintenance=audit_action in ("create", "refresh", "recheck"))
    upgrading = "upgrade" in existing.values()
    for path, action in existing.items():
        if (upgrading or action == "refresh") and job_busy(client, path):
            blockers.append("Job busy: " + path)
    if not blockers and not warnings:
        print(f"Required plugins active. {len(AGENTS)} linux agents online, {4 * len(AGENTS)} executors.")
    for warning in warnings:
        print("WARNING", warning)
    if audit_action == "busy":
        blockers.append("Maintenance busy")
    if blockers:
        for problem in blockers:
            print("ERROR", problem)
        raise SystemExit(2)
    if args.deploy:
        for path, role in pending:
            print(sync(client, path, role, enabled, apply=True, revision=revision), path, "verified", flush=True)
    elif pending or warnings:
        raise SystemExit(2)


if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyError, ET.ParseError, ValueError, subprocess.SubprocessError, http.client.HTTPException) as exc:
        raise SystemExit(str(exc)) from exc
