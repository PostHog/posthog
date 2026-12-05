#!/usr/bin/env node

// Builds the property bag for the `trunk_lane_targets` event from a PR's
// changed files and the target set trunk-impacted-targets.js computed for them.
//
// WHAT THIS MEASURES: the cost side of lane assignment — how often a PR widens,
// which rule widened it, and how many lanes it ends up claiming. It cannot
// measure the safety side. A lane is wrong when two conflicting PRs get
// disjoint targets and merge in parallel, and neither the file list nor the
// target set can show that; it takes Trunk's record of what actually ran
// together plus master's post-merge result. Read a falling lane count as
// cheaper queueing, never as evidence the rules are correct.
//
// Raw paths are deliberately not sent. A PR can touch thousands of them, they
// blow past property limits, and in aggregate the directory histogram answers
// the same questions. The first exception is tripwire_files, which names the
// handful of paths that widened the PR, because that is the field that says
// which rule to go tune, alongside tripwire_domains for how far each one reached.
// The second is the two cross_lane file lists, capped the same way, because the
// CI report names those files to the author.
//
// Input:  changed file paths, one per line, on stdin
//         IMPACTED_TARGETS — the JSON uploaded to Trunk, {"impactedTargets": ...}
// Output: JSON object of event properties on stdout

const crypto = require('crypto')
const fs = require('fs')
const path = require('path')
const {
    ALL,
    allKnownTargets,
    buildContext,
    computeTargets,
    extendContext,
    findDeletedFiles,
    isTripwire,
    tripwireDomain,
    withoutHoglint,
    REPO_ROOT,
} = require('./trunk-impacted-targets')
const { crossLaneFiles } = require('./trunk-cross-lane')

// Enough to name the culprit without turning a wide PR into a huge payload.
const MAX_LISTED = 20

function domainOf(target) {
    const prefix = target.split(':')[0]
    return ['py', 'fe', 'rust', 'svc', 'node', 'tools', 'agents', 'prose'].includes(prefix) ? prefix : 'other'
}

// A widened PR now uploads the enumerated target list rather than "ALL", so a
// widening and a genuinely repo-wide change are the same array and only the
// universe tells them apart. Without it the dashboard would read every widening
// as a PR that legitimately claimed every lane, which is the distinction this
// event exists to make.
function buildProperties(changedFiles, impactedTargets, universe, crossLane = null, semgrepDomains = null) {
    const targets = Array.isArray(impactedTargets) ? impactedTargets : []
    const isAll = impactedTargets === ALL || (Boolean(universe) && targets.length === universe.length)
    const isProse = targets.length === 1 && targets[0] === 'prose'

    const targetDomains = {}
    for (const target of targets) {
        const domain = domainOf(target)
        targetDomains[domain] = (targetDomains[domain] || 0) + 1
    }

    const topDirs = {}
    const products = new Set()
    for (const file of changedFiles) {
        const segments = file.split('/')
        topDirs[segments[0]] = (topDirs[segments[0]] || 0) + 1
        if (segments[0] === 'products' && segments.length > 1) {
            products.add(segments[1])
        }
    }

    const tripwireFiles = changedFiles.filter(isTripwire)

    // Which blast radius each tripwire claimed, so a domain that turns out to
    // widen more than its share is visible without re-deriving it from paths.
    const tripwireDomains = {}
    for (const file of tripwireFiles) {
        let domain = tripwireDomain(file)
        if (domain === 'semgrep') {
            try {
                semgrepDomains = semgrepDomains || buildContext(REPO_ROOT).semgrepDomains || new Map()
                domain = semgrepDomains.get(file) || 'universal'
            } catch (error) {
                domain = 'universal'
            }
        }
        // A cross-domain rule holds a list of members (domains or explicit
        // {lanes: [...]} objects); one stable joined key keeps the counts per
        // rule rather than per member.
        if (Array.isArray(domain)) {
            domain = domain
                .map((member) => (member && typeof member === 'object' ? member.lanes.join('+') : member))
                .join('+')
        } else if (domain && typeof domain === 'object') {
            domain = domain.lanes.join('+')
        }
        tripwireDomains[domain] = (tripwireDomains[domain] || 0) + 1
    }

    return {
        changed_file_count: changedFiles.length,
        changed_top_dirs: topDirs,
        changed_products: [...products].sort().slice(0, MAX_LISTED),
        changed_product_count: products.size,
        is_all: isAll,
        is_prose: isProse,
        target_count: targets.length,
        targets: targets.slice(0, MAX_LISTED),
        target_domains: targetDomains,
        tripwire_files: tripwireFiles.slice(0, MAX_LISTED),
        tripwire_domains: tripwireDomains,
        // Null when no verdict could be given.
        cross_lane: crossLane ? crossLane.mixed : null,
        cross_lane_heavy_files: crossLane ? crossLane.heavyFiles.slice(0, MAX_LISTED) : [],
        cross_lane_light_files: crossLane ? crossLane.lightFiles.slice(0, MAX_LISTED) : [],
        cross_lane_heavy_file_count: crossLane ? crossLane.heavyFiles.length : 0,
        cross_lane_light_file_count: crossLane ? crossLane.lightFiles.length : 0,
        // Separates the three ways a PR ends up in one lane: a rule that
        // deliberately widened it, a path no rule claimed (the early warning
        // that the script needs a rule for a directory someone just added), and
        // the degraded case where the diff itself failed and the file list
        // never reached the script.
        widening_reason: !isAll
            ? null
            : changedFiles.length === 0
              ? 'diff_unavailable'
              : tripwireFiles.length > 0
                ? 'tripwire'
                : 'unclassified_path',
    }
}

function summarizeLane(changedFiles, impactedTargets, context, deletedFiles = null) {
    let universe = null
    try {
        universe = context ? allKnownTargets(context) : null
    } catch (error) {
        console.error(`Could not enumerate the target universe (${error.message}); is_all reports the sentinel only`)
    }
    let crossLane = null
    if (context) {
        try {
            crossLane = crossLaneFiles(
                changedFiles,
                extendContext(context, { deletedFiles: deletedFiles ?? findDeletedFiles(changedFiles) })
            )
        } catch (error) {
            console.error(
                `Could not classify the change set by lane side (${error.message}); cross_lane reports unknown`
            )
        }
    }
    return buildProperties(changedFiles, impactedTargets, universe, crossLane, context?.semgrepDomains)
}

// Bump when a field changes meaning, so a reader of old artifacts can tell the shapes apart.
const CLAIMS_FORMAT = 1

// The lane rules a claim was computed with. Two runs with the same value applied the same rules,
// so their claims can be compared even when their head SHAs differ. hoglint_run.py pins the
// Hoglint version, which decides the import graph, and resolve-changed-files.sh decides which
// files a claim starts from.
const POLICY_FILES = ['trunk-impacted-targets.js', 'hoglint-evidence.js', 'hoglint_run.py', 'resolve-changed-files.sh']

function policyRevision() {
    const hash = crypto.createHash('sha256')
    for (const file of POLICY_FILES) {
        hash.update(fs.readFileSync(path.join(__dirname, file)))
    }
    return hash.digest('hex').slice(0, 16)
}

// The lanes each file claims on its own, its dependent cascade included, grouped by identical
// claim, so a widened PR shows the files that widened it. Rules over the whole change set, such as
// the rust crate closure, can make the PR's targets differ from the union of these, so the
// top-level targets stay the record of what was uploaded.
function attributeFiles(changedFiles, context, hoglint) {
    const fileContext = hoglint.watched_status === '' ? withoutHoglint(context) : context
    const groups = new Map()
    for (const file of changedFiles) {
        let targets
        try {
            targets = computeTargets([file], fileContext)
        } catch (error) {
            // The same answer the target script gives when its computation fails.
            targets = ALL
        }
        const key = JSON.stringify(targets)
        if (!groups.has(key)) {
            groups.set(key, { targets, files: [] })
        }
        groups.get(key).files.push(file)
    }
    return [...groups.values()]
}

// The full record of a lane decision, for the claims artifact: every target, the rules and the
// Hoglint answer it was computed with, and the files behind each claim. `hoglint` is
// watchedTelemetry's answer, with an empty status when no Hoglint run happened.
function describeClaims(changedFiles, impactedTargets, context, hoglint) {
    let universe = null
    try {
        universe = context ? allKnownTargets(context) : null
    } catch (error) {
        console.error(`Could not enumerate the target universe (${error.message}); is_all reports the sentinel only`)
    }
    const targets = Array.isArray(impactedTargets) ? impactedTargets : []
    return {
        format: CLAIMS_FORMAT,
        policy: policyRevision(),
        targets: impactedTargets,
        is_all: impactedTargets === ALL || (Boolean(universe) && targets.length === universe.length),
        hoglint,
        by_file: context && changedFiles.length > 0 ? attributeFiles(changedFiles, context, hoglint) : null,
    }
}

module.exports = { buildProperties, describeClaims, summarizeLane }

if (require.main === module) {
    const changedFiles = fs
        .readFileSync(0, 'utf8')
        .split('\n')
        .map((line) => line.trim())
        .filter(Boolean)
    let impactedTargets
    try {
        impactedTargets = JSON.parse(process.env.IMPACTED_TARGETS || '{}').impactedTargets
    } catch (error) {
        console.error(`Could not read IMPACTED_TARGETS (${error.message}); reporting the file side only`)
    }
    let context = null
    try {
        context = buildContext(REPO_ROOT)
    } catch (error) {
        console.error(`Could not build the lane context (${error.message})`)
    }
    process.stdout.write(JSON.stringify(summarizeLane(changedFiles, impactedTargets, context)))
}
