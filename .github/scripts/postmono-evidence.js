// The envelope every PostMono evidence producer in JS writes: revision stamps and an atomic write.
// tools/postmono-posthog/postmono_posthog/evidence_file.py is the Python twin.
//
// pick compares `base` and `head` with the revisions it diffed, so a file left from another revision
// reads as missing. The file appears only once it is whole, so a producer that fails or is killed
// while it writes leaves no file, which also reads as missing and widens the plan.

const fs = require('fs')
const path = require('path')

// A full commit id: SHA-1 or SHA-256 object format. An abbreviated id or a ref name could match another revision.
const FULL_SHA = /^(?:[0-9a-f]{40}|[0-9a-f]{64})$/

function checkStamps({ base, head }) {
    for (const [name, value] of [
        ['base', base],
        ['head', head],
    ]) {
        if (!FULL_SHA.test(value ?? '')) {
            throw new Error(`${name} ${JSON.stringify(value)} is not a full commit id`)
        }
    }
}

// Writes `data` stamped with base and head to `file`, through a temporary file beside it, since a
// rename is atomic only inside one filesystem.
function writeStampedEvidence(file, data, { base, head }) {
    checkStamps({ base, head })
    if ('base' in data || 'head' in data) {
        throw new Error('the evidence already sets a stamp; only the writer stamps it')
    }
    const text = JSON.stringify({ ...data, base, head }, null, 2) + '\n'
    const temporary = path.join(path.dirname(file), `.${path.basename(file)}.tmp-${process.pid}`)
    try {
        const handle = fs.openSync(temporary, 'w')
        try {
            fs.writeSync(handle, text)
            fs.fsyncSync(handle)
        } finally {
            fs.closeSync(handle)
        }
        fs.renameSync(temporary, file)
    } finally {
        fs.rmSync(temporary, { force: true })
    }
}

// --name value pairs -> { name: value }. Throws on a flag it does not know or one without a value.
function parseFlags(argv, known) {
    const flags = {}
    for (let index = 0; index < argv.length; index += 2) {
        const name = argv[index]?.replace(/^--/, '')
        if (!known.includes(name) || argv[index + 1] === undefined) {
            throw new Error(`usage: ${known.map((flag) => `--${flag} <value>`).join(' ')}`)
        }
        flags[name] = argv[index + 1]
    }
    return flags
}

module.exports = { FULL_SHA, checkStamps, parseFlags, writeStampedEvidence }
