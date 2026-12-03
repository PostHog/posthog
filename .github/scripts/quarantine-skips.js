// The products .test_quarantine.json skips, read one way for every caller: the backend facts
// producer, the quarantine-lift producer and turbo-discover.js --full.
//
// Schema contract: tools/hogli-commands/hogli_commands/quarantine/core.py. This reads a deliberately
// trivial subset of it: pytest entries with an explicit `product:<dashed-name>` selector and
// `mode: "skip"` drop the whole product (mode "run" entries need no matrix change, their tests
// xfail in-shard). ISO date strings compare lexicographically; an entry is active while
// today <= expires.

const { execFileSync } = require('child_process')
const fs = require('fs')

const QUARANTINE_FILE = '.test_quarantine.json'
const PRODUCT_PREFIX = 'product:'

// -> the dashed product names a quarantine file's text skips. Throws on text that is not JSON.
function quarantinedSkipNames(jsonText, todayISO) {
    const parsed = JSON.parse(jsonText)
    if (parsed?.version !== 1 || !Array.isArray(parsed.entries)) {
        return new Set()
    }
    const names = new Set()
    for (const entry of parsed.entries) {
        if (typeof entry?.id !== 'string' || !entry.id.startsWith(PRODUCT_PREFIX)) {
            continue
        }
        if ((entry.runner ?? 'pytest') !== 'pytest' || entry.mode !== 'skip') {
            continue
        }
        if (typeof entry.expires !== 'string' || entry.expires < todayISO) {
            continue
        }
        names.add(entry.id.slice(PRODUCT_PREFIX.length))
    }
    return names
}

// A missing or malformed file skips nothing, so it can only run more.
function headQuarantinedSkipNames(todayISO, file = QUARANTINE_FILE) {
    try {
        return quarantinedSkipNames(fs.readFileSync(file, 'utf-8'), todayISO)
    } catch (e) {
        console.error(`Warning: could not read ${file} (${e.message}), quarantine ignored`)
        return new Set()
    }
}

// -> the names the file skipped at `revision`, or null when that revision's file cannot be read.
// A revision without the file skipped nothing.
function revisionQuarantinedSkipNames(revision, todayISO, file = QUARANTINE_FILE) {
    let text
    try {
        text = execFileSync('git', ['show', `${revision}:${file}`], {
            encoding: 'utf-8',
            stdio: ['pipe', 'pipe', 'pipe'],
            maxBuffer: 50 * 1024 * 1024,
        })
    } catch (e) {
        const stderr = e.stderr?.toString() ?? ''
        if (/does not exist|exists on disk, but not in/.test(stderr)) {
            return new Set()
        }
        return null
    }
    try {
        return quarantinedSkipNames(text, todayISO)
    } catch {
        return null
    }
}

module.exports = {
    QUARANTINE_FILE,
    quarantinedSkipNames,
    headQuarantinedSkipNames,
    revisionQuarantinedSkipNames,
}
