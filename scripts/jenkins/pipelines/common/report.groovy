def runTest(String command, Map row, boolean stashTool, Map group) {
    long started = System.currentTimeMillis()
    long finished = 0
    int status = -1
    int verdict = -1
    String stoppedBy = ''
    boolean publishing = false
    try {
        // Reserve exit 124 for the command deadline. A normal exit 124 is a
        // test failure. Jenkins still bounds a stuck agent and handles cancellation.
        status = timeout(time: row.minutes + 1, unit: 'MINUTES') {
            sh(label: "tg-check-${env.CHECK_ID}", returnStatus: true, script: """#!/usr/bin/env bash
set -uo pipefail
timeout --kill-after=30s ${row.minutes}m bash -c '
    "\$@"
    rc=\$?
    if [[ \$rc == 124 ]]; then exit 1; fi
    exit "\$rc"
' check ${command} 2>&1 | tee "\$OUT/test.log" | sed -u "s/^/[tg:\$CHECK_ID] /"
""")
        }
        finished = System.currentTimeMillis()
        if (status == 124) {
            row.timedOut = true
            error("Test timed out for ${env.JOB_KEY} after ${row.minutes} minutes")
        }
        if (status != 0) {
            error("Test execution failed for ${env.JOB_KEY} (exit ${status})")
        }
        if (stashTool) {
            publishing = true
            stash name: 'prepared-xtask', includes: 'target/jenkins/prepared/tg-xtask'
            publishing = false
        }
    } catch (InterruptedException stop) {
        stoppedBy = group?.failed ?: ''
        throw stop
    } finally {
        try {
            long elapsed = (finished ?: System.currentTimeMillis()) - started
            row.note = "${(long)(elapsed / 1000.0)}s"
            if (status > 0) { row.note += " · exit ${status}" }
            if (publishing) { row.note += ' · xtask stash failed' }
            if (stoppedBy) { row.note += " · stopped after ${stoppedBy}" }
            withEnv(["RUN_STATUS=${status}", "STOPPED_BY=${stoppedBy}", "XTASK_STASH_FAILED=${publishing}",
                     "PUBLIC_CHECK=${row.publish ?: false}",
                     "DURATION=${elapsed / 1000.0}"]) {
                verdict = sh(returnStatus: true, script: 'python3 "$CONTROL_DIR/scripts/jenkins/reports/junit.py" "$CONTROL_DIR/record.json"')
            }
            if (row.publish) {
                dir(env.CONTROL_DIR) {
                    if (fileExists('check-note')) {
                        def lines = readFile(file: 'check-note', encoding: 'UTF-8').readLines()
                        if (lines && lines[0] != '-' && lines[0] ==~ /[a-zA-Z0-9_.\/,:() -]{1,280}/) {
                            row.note += ' · ' + lines[0]
                        }
                        row.diagnostics = lines.drop(1).take(180)
                    }
                }
            }
            junit skipPublishingChecks: true, testResults: "target/jenkins/${env.JOB_KEY}/report.xml"
        } catch (Exception failure) {
            if (status == 0 && !publishing) {
                if (!(failure instanceof InterruptedException)) { row.note = 'JUnit publication failed' }
                throw failure
            }
            echo "WARNING: JUnit publication also failed for ${env.JOB_KEY}. Preserving the original failure."
        }
    }
    if (verdict != 0) {
        error("Invalid or unsuccessful test results for ${env.JOB_KEY}")
    }
}

return this
