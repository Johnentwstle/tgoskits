// Installed inline so no SCM is contacted before source selection.
String ref = params.CI_REF ?: ''
String expected = '', control = '', request = '', event = 'workflow_dispatch', since = '', tree = ''
// A colon cannot occur in a Git branch. Automated triggers pin their event revision here.
boolean hybrid = false
String retryPlan = ''
if (ref.startsWith('ci:')) {
    def parts = ref.split(':', -1)
    int fieldCount = parts.size()
    if (fieldCount >= 8 && parts[-1].startsWith('retry=')) {
        retryPlan = parts[-1].substring(6)
        if (env.JOB_BASE_NAME != 'tgoskits-ci' || params.CI_SOURCE == 'atomgit' ||
            !parts[2].startsWith('gh-') || !(retryPlan ==~ /[1-9][0-9]*[.][1-9][0-9]*[.][a-z0-9,-]+/)) {
            error 'Invalid retry selector'
        }
        // Count only the base fields. Jenkins rejects take(Object[], int).
        fieldCount -= 1
    }
    if (!(fieldCount in [7, 8])) { error 'Invalid CI reference' }
    expected = parts[1]
    request = parts[2]
    event = parts[3]
    since = parts[4]
    tree = parts[5]
    ref = parts[6]
    hybrid = event in ['full', 'incremental']
    if (fieldCount != (hybrid ? 8 : 7)) { error 'Invalid CI reference' }
    if (!(expected ==~ /[0-9a-f]{40}/) || !(request ==~ /gh-[1-9][0-9]*-[1-9][0-9]*|[0-9a-f]{32}|atomgit-[0-9]+/) ||
        (!hybrid && !(event in ['push', 'pull_request', 'push_pr', 'workflow_dispatch'])) ||
        (since && !(since ==~ /[0-9a-f]{40}/)) || (tree && !(tree ==~ /[0-9a-f]{40}/))) {
        error 'Invalid CI request'
    }
    if (event in ['pull_request', 'push_pr'] && !since) { error 'Missing PR base' }
    if (hybrid) {
        String base = parts[7]
        // Only a full mainline or manual run carries a Clippy-only comparison.
        boolean clippyOnly = event == 'full' && since && !base
        if (tree || (base && !(base ==~ /[0-9a-f]{40}/)) ||
            (ref && !(clippyOnly && ref in ['refs/heads/dev', 'refs/heads/main'])) ||
            (!clippyOnly && (event == 'incremental') != (since != '')) ||
            base == '0' * 40 || since == '0' * 40) {
            error 'Invalid hybrid plan'
        }
        control = base ?: expected
        // A full PR still requires isolation. A push may also have a comparison base.
        event = base ? 'pull_request' : (clippyOnly && !ref ? 'workflow_dispatch' : 'push')
    } else {
        control = event == 'pull_request' ? since : expected
        if (event == 'push_pr') { event = 'pull_request' }
    }
} else if (ref.startsWith('register:')) {
    control = ref.substring(9)
    if (!(control ==~ /[0-9a-f]{40}/)) { error 'Invalid registration revision' }
    ref = ''
}
String branch = ref.replaceFirst('^refs/heads/', '')
boolean dailyTimer = env.JOB_BASE_NAME == 'tgoskits-ci' &&
    !currentBuild.getBuildCauses('hudson.triggers.TimerTrigger$TimerTriggerCause').isEmpty()
if (!branch && (dailyTimer || env.JOB_BASE_NAME in ['tgoskits-starry-apps', 'tgoskits-axvisor-nightly', 'tgoskits-benchmarks'])) {
    branch = env.TGOSKITS_BRANCH ?: ''
}
String source = params.CI_SOURCE ?: 'github'
String parent = params.PARENT_BUILD ?: ''
if (parent && !(parent ==~ /[1-9][0-9]*/)) { error 'Invalid parent build' }
def repos = [github: 'https://github.com/rcore-os/tgoskits.git',
             atomgit: 'https://gitcode.com/rcore-os/tgoskits.git']
def entry
String revision = ''
timeout(time: 10, unit: 'MINUTES') {
    node('linux && (qcls1-01 || qcls1-02 || qcls1-03 || qcls1-04 || qcls2-01 || qcls2-02 || qcls2-03 || qcls2-04)') {
        dir("${pwd(tmp: true)}/tg-bootstrap") {
            deleteDir()
            try {
                String path = 'scripts/jenkins/pipelines/pipeline.groovy'
                if (parent) {
                    copyArtifacts projectName: '/TGOSKits/Common/tgoskits-ci', selector: specific(parent),
                                  filter: "ci-source,ci-branch,${path}", fingerprintArtifacts: false
                    source = readFile('ci-source').trim()
                    branch = readFile('ci-branch').trim()
                }
                if (!repos.containsKey(source)) { error 'Unknown CI source' }
                if (source == 'atomgit' && !branch) { error 'AtomGit requires CI_REF' }
                if (!parent) {
                    deleteDir()
                    withEnv(["BOOT_SHA=${control}", "GIT_CI_BRANCH=${branch}", "BOOT_REPO=${repos[source]}", 'GIT_TERMINAL_PROMPT=0']) {
                        retry(2) {
                            revision = sh(returnStdout: true, script: '''#!/usr/bin/env bash
set -euo pipefail
git init -q
git remote remove origin 2>/dev/null || true
git remote add origin "$BOOT_REPO"
ref=HEAD
if [[ -n "${GIT_CI_BRANCH:-}" ]]; then
    git check-ref-format "refs/heads/$GIT_CI_BRANCH"
    ref="refs/heads/$GIT_CI_BRANCH"
fi
path=scripts/jenkins/pipelines/pipeline.groovy
mkdir -p scripts/jenkins/pipelines
export GIT_NO_REPLACE_OBJECTS=1
# Leave time for a pinned fallback and retry. Reading a filtered blob may also contact origin.
if timeout -k 5s 90s git -c protocol.version=2 fetch --no-tags --depth=1 --filter=blob:none origin "${BOOT_SHA:-$ref}" &&
   timeout -k 5s 90s git show "FETCH_HEAD:$path" >"$path"; then
    actual=$(git rev-parse --verify 'FETCH_HEAD^{commit}')
else
    status=$?
    if [[ "$status" == 124 || "$status" == 137 ]]; then
        echo 'Git bootstrap timed out' >&2
    fi
    # Manual branch resolution and AtomGit always require a live remote.
    [[ "$BOOT_REPO" == https://github.com/rcore-os/tgoskits.git && "${BOOT_SHA:-}" =~ ^[0-9a-f]{40}$ ]]
    root="${TGOSKITS_CACHE_DIR:-$HOME/.cache/tgoskits-jenkins}/git"
    repo="$root/tgoskits.git"
    [[ "$root" = /* && ! -L "$root" && ! -L "$root/tgoskits.lock" ]]
    exec 9>>"$root/tgoskits.lock"
    flock -s -w 15 9
    for item in "$repo" "$repo/objects" "$repo/config" "$repo/refs" "$repo/objects/info/alternates" "$repo/tgoskits-repair"; do
        [[ ! -L "$item" ]]
    done
    [[ ! -e "$repo/objects/info/alternates" && ! -e "$repo/tgoskits-repair" ]]
    export GIT_DIR="$repo"
    [[ "$(git rev-parse --is-bare-repository)" = true ]]
    [[ "$(git config --local --no-includes --get tgoskits.cacheVersion)" = 2 ]]
    actual=$(git rev-parse --verify "$BOOT_SHA^{commit}")
    git show "$actual:$path" >"$path"
    echo 'Using pinned bootstrap from the Git cache.' >&2
fi
[[ -z "${BOOT_SHA:-}" || "$actual" == "$BOOT_SHA" ]]
echo "$actual"
''').trim()
                            if (!(revision ==~ /[0-9a-f]{40}/)) { error 'Invalid control revision' }
                        }
                    }
                }
                echo 'Jenkins bootstrap verified'
                if (!readFile(path).contains('def runPipeline()')) { error 'Publish the shared Pipeline before deployment' }
                withEnv(['TG_BOOTSTRAP_LOAD=true']) { entry = load path }
            } finally {
                deleteDir()
            }
        }
    }
}
// Release the executor before waiting on the other pipelines.
withEnv(["TG_RETRY_PLAN=${retryPlan}", "TG_HYBRID_PLAN=${hybrid}", "TG_TEST_SHA=${expected}", "TG_CONTROL_SHA=${revision}", "GIT_CI_BRANCH=${branch}", "CI_SOURCE=${source}",
         "CI_REF=${ref}", "CI_EVENT=${event}", "SINCE_REF=${since}", "CLIPPY_TREE_BASE=${tree}",
         "PLAN_REQUEST=${request ?: env.BUILD_TAG}", "GIT_CI_URL=${repos[source]}"]) {
    entry.runPipeline()
}
