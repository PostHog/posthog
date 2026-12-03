#!/usr/bin/env node

// PostMono reach evidence for quarantine lifts: the units whose skip-mode entry in
// .test_quarantine.json the base revision had and the head no longer has. Lifting a quarantine
// must run the product again, on a ready PR after a full pass too, so the reach names it.
//
// Usage: node .github/scripts/quarantine-lifts.js --base <sha> --head <sha> --out <file> [--today YYYY-MM-DD]
// Writes PostMono's reach format 1, stamped, and atomically. A base file that cannot be read writes
// `complete: false`, which widens the plan.

const { execFileSync } = require('child_process')

// The repo files this producer reads besides the diff. PostMono's producer registry reads the line after the marker.
// postmono: producer-inputs
const PRODUCER_INPUTS = ['.github/scripts/quarantine-skips.js', '.github/scripts/postmono-evidence.js']
const { parseFlags, writeStampedEvidence } = require('./postmono-evidence')
const { headQuarantinedSkipNames, revisionQuarantinedSkipNames } = require('./quarantine-skips')

const UNITS_DIR = 'products'

// The quarantine file names a product by its dashed name: the directory with `_` as `-`.
function dashedName(unit) {
    return unit.replace(/_/g, '-')
}

function unitIds(revision) {
    const output = execFileSync('git', ['ls-tree', '-d', '--name-only', `${revision}:${UNITS_DIR}`], { encoding: 'utf-8' })
    return output.split('\n').filter(Boolean)
}

// -> the reach answer for the skip names at the base and at the head. Null base names mean unreadable.
function liftReach(units, baseNames, headNames) {
    if (baseNames === null) {
        return { format: 1, complete: false, targets: [] }
    }
    const targets = units.filter((unit) => baseNames.has(dashedName(unit)) && !headNames.has(dashedName(unit)))
    return { format: 1, complete: true, targets: targets.sort() }
}

function main() {
    const flags = parseFlags(process.argv.slice(2), ['base', 'head', 'out', 'today'])
    const today = flags.today ?? new Date().toISOString().slice(0, 10)
    const answer = liftReach(
        unitIds(flags.head),
        revisionQuarantinedSkipNames(flags.base, today),
        headQuarantinedSkipNames(today)
    )
    console.error(`Quarantine lifts since ${flags.base}: ${JSON.stringify(answer)}`)
    writeStampedEvidence(flags.out, answer, { base: flags.base, head: flags.head })
}

module.exports = { dashedName, liftReach, PRODUCER_INPUTS }

if (require.main === module) {
    main()
}
