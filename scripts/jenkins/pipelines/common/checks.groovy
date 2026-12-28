// One Check per phase. The gate consumes stable row data, independent of Markdown.
def groupName(List rows) {
    def names = [static: 'Preflight', workspace: 'Workspace', arceos: 'ArceOS',
                 starry: 'StarryOS', axvisor: 'AxVisor']
    String phase = rows[0].phase
    if (!names[phase] || rows.any { it.phase != phase }) { error 'Invalid GitHub group' }
    return "Jenkins / ${names[phase]}"
}

def groupOutput(List rows, String sha) {
    def labels = [pending: '⏳ Pending', running: '🔄 Running', success: '✅ Passed',
                  failure: '❌ Failed', timed_out: '⏱️ Timed out', cancelled: '⚪ Cancelled']
    def failures = []
    def others = []
    def records = []
    def counts = [:]
    for (def row : rows) {
        String result = row.result ?: 'pending'
        if (!labels[result]) { error 'Invalid group result' }
        counts[result] = (counts[result] ?: 0) + 1
        String note = row.note ?: '-'
        if (!(note ==~ /[a-zA-Z0-9_.\/,:() ·-]{1,400}/)) { note = '-' }
        records << [row.id, result, note]
        def section = result in ['failure', 'timed_out'] ? failures : others
        section << "| `${row.id}` | ${labels[result]} | `${note}` |"
    }
    def parts = ["${counts.success ?: 0}/${rows.size()} passed"]
    def descriptions = [failure: 'failed', timed_out: 'timed out', cancelled: 'cancelled', running: 'running', pending: 'pending']
    for (String key : descriptions.keySet()) {
        if (counts[key]) { parts << "${counts[key]} ${descriptions[key]}" }
    }
    def lines = ['| Check | Result | Details |', '| --- | --- | --- |'] + failures + others
    String table = lines.join('\n')
    String summary = parts.join(' · ')
    // Reserve room for every failed check before adding optional metrics.
    int budget = failures ? (int) ((55000 - table.length()) / failures.size()) : 0
    def panels = []
    for (int i = 0; i < rows.size(); i++) {
        def row = rows[i]
        String result = records[i][1]
        boolean failed = result in ['failure', 'timed_out']
        def errors = []
        def context = []
        def details = []
        boolean diagnostic = failed
        for (String line : (row.diagnostics ?: [])) {
            if (line == '---') { diagnostic = false; continue }
            if (!(line ==~ /[a-zA-Z0-9_.\/,:() -]{1,280}/)) { continue }
            if (diagnostic && line ==~ /L[0-9]+ .+/) {
                context << line
            } else if (diagnostic && (line.startsWith('PASS qemu/') || line.startsWith('FAIL qemu/'))) {
                String icon = line.startsWith('PASS ') ? '✅' : '❌'
                errors << "- ${icon} `${line.substring(5)}`"
            } else if (diagnostic && line ==~ /(?:[A-Za-z0-9_-]+\/)+[A-Za-z0-9_-]+\.rs:[0-9]+:[0-9]+/) {
                def loc = line.tokenize(':')
                errors << "- **Source** [`${line}`](https://github.com/rcore-os/tgoskits/blob/${sha}/${loc[0]}#L${loc[1]})"
            } else if (diagnostic && line == 'cause unconfirmed') {
                errors << '- No public error matched. Check `test.log` in Jenkins.'
            } else {
                (diagnostic ? errors : details) << "- `${line}`"
            }
        }
        String title = "${labels[result]} · ${row.id}"
        if (failed) {
            if (!errors) { errors << "- `${records[i][2]}`" }
            String block = "\n\n### ${title}\n\n" + errors.join('\n')
            if (context && block.length() + 120 < budget) {
                int room = budget - block.length() - 100
                def excerpt = []
                for (String line : context) {
                    room -= line.length() + 1
                    if (room < 0) { excerpt << '...'; break }
                    excerpt << line
                }
                block += '\n\n**test.log** · filtered lines\n\n```text\n' + excerpt.join('\n') + '\n```'
            }
            if (summary.length() + block.length() + table.length() < 60000) { summary += block }
        }
        if (details) {
            if (failed) { title = "Metrics · ${row.id}" }
            panels << "\n\n<details><summary>${title}</summary>\n\n" + details.join('\n') + '\n\n</details>'
        }
    }
    summary += '\n\n' + table
    for (String panel : panels) {
        if (summary.length() + panel.length() < 60000) { summary += panel }
    }
    return [summary: summary, data: records]
}

// One writer per group. No executor or GitHub request is needed for an idle poll.
def runGroup(Map tasks, List rows, Closure update) {
    def progress = [done: false]
    parallel tests: {
        try { parallel tasks } finally { progress.done = true }
    }, publish: {
        def last = rows.collect { ['pending', null] }
        while (!progress.done) {
            def states = rows.collect { [it.result ?: 'pending', it.note] }
            if (states != last) {
                try {
                    update()
                    last = states
                } catch (InterruptedException stop) {
                    throw stop
                } catch (Exception unavailable) {
                    echo 'Cannot refresh GitHub group results. Will retry.'
                }
            }
            for (int i = 0; i < 6 && !progress.done; i++) { sleep time: 5, unit: 'SECONDS' }
        }
    }
}

return this
