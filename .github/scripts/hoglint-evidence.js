#!/usr/bin/env node

// The Hoglint evidence that backend test selection (turbo-discover.js) and merge-queue lane
// assignment (trunk-impacted-targets.js) both read: the product import graph and the watched sets.
// Both scripts take it from this module, so the lane script keeps working when turbo-discover.js goes,
// and the two answers cannot drift apart.

const { execFileSync } = require('child_process')
const crypto = require('crypto')
const fs = require('fs')
const os = require('os')
const path = require('path')

const EXEC_OPTS = { encoding: 'utf-8', stdio: ['pipe', 'pipe', 'pipe'], maxBuffer: 50 * 1024 * 1024 }

// --- hoglint: the watched sets and the dependent cascade ---
// When a product's contract changes, Turbo's graph has no edges to the
// products that depend on it (no workspace deps, no `dependsOn`), so those
// dependents never get retested — see #70556. Hoglint's import map is the graph
// we actually have: it walks the real imports of every Python file under
// hoglint.toml's source roots, the same import graph `hoglint compare` checks
// in CI, so it can't drift from what's importable. It reads the files, so an
// import no config names (a module path in a string, a test that imports
// another product's facade) still cascades. `hoglint watched` collapses it into
// the product graph, which this module walks to compute who transitively
// depends on a changed product's contract.
//
// A product's contract is its watched set: the files `hoglint watched` names
// because code outside the product runs or reaches them, every file of its
// facade, presentation and migrations, and the package __init__.py files
// above them, with their closure: every product file those run in turn.
// Hoglint derives the set from the tree; nobody keeps a list.
//
// One `hoglint watched` run writes both answers. hoglint_run.py pins Hoglint
// and Django in its PEP 723 block and runs under `uv run --no-project`, so the
// callers need uv and nothing from the Python project.
const HOGLINT_RUN_SCRIPT = path.join(__dirname, 'hoglint_run.py')
const PRODUCTS_DIR = 'products/'

// Turbo package names are dashed; product directories are underscored. Every
// boundary crossing goes through these, so the convention is stated once
// rather than re-derived at each call site.
const productToModule = (product) => product.replace(/-/g, '_')
const moduleToProduct = (module) => module.replace(/_/g, '-')

// The product that owns a file path from the map, or null for a file outside
// products/ (posthog, ee, common, tools) and for the loose files directly under
// products/ (conftest.py, __init__.py).
function productOfFile(file) {
    if (!file.startsWith(PRODUCTS_DIR)) {
        return null
    }
    const [product, rest] = file.slice(PRODUCTS_DIR.length).split('/', 2)
    return rest === undefined ? null : product
}

// Reverse transitive closure over the product graph: who (transitively)
// depends on any of `changedProducts`? Input/output are Turbo-style names
// (dashes); moduleGraph keys/values are directory names (underscores) — convert
// at the boundary in both directions, since a mismatch here doesn't error,
// it just silently returns nothing (a false negative — exactly the bug this
// is fixing).
//
// Deliberately never traverses through posthog/ee (moduleGraph has already
// dropped them as nodes): routing through core degenerates the cascade to
// "every product" — most products depend on core and core depends on most
// products, so any path through it reaches the whole graph. Core's own tests
// aren't at risk either way — a contract change already forces runLegacy so
// the full Django suite runs. The accepted gap is the mediated path (product
// A -> a core wrapper -> product X's facade); measurement showed it's mostly
// either unreachable (no product imports the file) or funnels through a few
// composition-root hubs where "imports Team" doesn't mean "depends on a
// product's behavior" — the residual after excluding those is a handful of
// narrow wrappers reaching at most a few products each.
//
// `direct` stops the walk after the first hop. A change in A can break C's
// tests through B without C ever importing A, so the merge gate stays
// transitive; see contractCascadeIsDirect for the runs that take one hop.
// Merge-queue lane assignment asks a narrower question and passes direct: true;
// see trunk-impacted-targets.js for why one hop is the boundary there.
function importDependents(changedProducts, moduleGraph, { direct = false } = {}) {
    const reverse = new Map()
    for (const [product, deps] of moduleGraph) {
        for (const dep of deps) {
            if (!reverse.has(dep)) {reverse.set(dep, [])}
            reverse.get(dep).push(product)
        }
    }

    const changedSet = new Set(changedProducts.map(productToModule))
    const visited = new Set()
    const queue = [...changedSet]
    while (queue.length > 0) {
        const current = queue.shift()
        for (const dependent of reverse.get(current) || []) {
            if (visited.has(dependent) || changedSet.has(dependent)) {continue}
            visited.add(dependent)
            if (!direct) {queue.push(dependent)}
        }
    }
    return [...visited].map(moduleToProduct)
}

// The JSON format of `hoglint watched` this script reads. Format 2 carries each product's closure
// and the product graph, so this script computes neither from the import map.
const WATCHED_FORMAT = 2
// A cold run takes about a minute. Past this the run counts as failed.
const HOGLINT_TIMEOUT_MS = 6 * 60 * 1000

// No product is isolated when Hoglint gives no complete answer: more tests, never fewer.
function unreadWatchedSets(status, digest = null) {
    return { status, digest, isolated: new Set(), watched: new Map() }
}

const isPlainObject = (value) => typeof value === 'object' && value !== null && !Array.isArray(value)
const isListOfStrings = (value) => Array.isArray(value) && value.every((item) => typeof item === 'string')

// Reads the product graph of the answer: product directory -> sorted product directories its
// files import, test files included. Files outside products/ (posthog, ee, common) are no node and
// route no edge; see importDependents for why. Every product with a file that imports or is
// imported is a key, so a reader can tell "no importers" from "not walked". Null when the graph
// cannot be read: callers widen on it.
function readProductGraph(graph) {
    if (!isPlainObject(graph) || !Object.values(graph).every(isListOfStrings)) {
        console.error(`::warning::hoglint's watched answer has no readable product graph — the dependent cascade widens to every product`)
        return null
    }
    return new Map(Object.entries(graph))
}

// Reads the groups of the answer into { status, digest, isolated, watched }:
//   status    'ok'; 'incomplete' when Hoglint says an unknown can make a set too small;
//             'unavailable' when a group has no readable closure
//   isolated  the product directories that pass the Isolated level
//   watched   product directory -> Set of the repo-relative paths whose change can break code
//             outside the product: Hoglint's closure of its watched files, symlink hops included
// A product that fails the level, or that is missing, is not isolated.
function readWatchedSets(answer, digest) {
    if (answer.complete !== true) {
        console.error(
            `::warning::hoglint's watched answer is incomplete (${JSON.stringify(answer.problems ?? [])}) — no product counts as isolated`
        )
        return unreadWatchedSets('incomplete', digest)
    }
    const isolated = new Set()
    const watched = new Map()
    for (const [product, group] of Object.entries(answer.groups)) {
        // An empty set would read as "no watched file changed" and skip Django.
        if (!isListOfStrings(group?.closure)) {
            console.error(`::warning::hoglint's watched answer has no readable closure for ${product} — no product counts as isolated`)
            return unreadWatchedSets('unavailable', digest)
        }
        watched.set(product, new Set(group.closure))
        if (group.passes === true) {
            isolated.add(product)
        }
    }
    return { status: 'ok', digest, isolated, watched }
}

// Reads the JSON of `hoglint watched` into { graph, watched }: the product graph or null
// (readProductGraph), and the watched sets (readWatchedSets). The digest is the start of the
// answer's sha256: the same tree, policy and engine give the same bytes, so the digest names the
// sets a selection read. Hoglint reads no import from a file it cannot parse, so a syntax error
// hides that file's imports. That cannot under-test here: a file broken on master fails ruff and
// every import of it, and a file the PR broke sits in a product Turbo already selects.
function parseWatchedAnswer(text) {
    let answer
    try {
        answer = JSON.parse(text)
    } catch (e) {
        console.error(
            `::warning::Could not parse hoglint's watched answer (${e.message}) — no product counts as isolated and the dependent cascade widens to every product`
        )
        return { graph: null, watched: unreadWatchedSets('unavailable') }
    }
    if (answer?.format !== WATCHED_FORMAT || !isPlainObject(answer.groups)) {
        console.error(
            `::warning::hoglint's watched answer is not format ${WATCHED_FORMAT} — no product counts as isolated and the dependent cascade widens to every product`
        )
        return { graph: null, watched: unreadWatchedSets('unavailable') }
    }
    const digest = crypto.createHash('sha256').update(text).digest('hex').slice(0, 16)
    return { graph: readProductGraph(answer.graph), watched: readWatchedSets(answer, digest) }
}

// The other repo paths a file runs through: each hop of a symlink chain, the real location of the
// file and of each hop (a symlinked directory on the way names a path that is not the file's own),
// and the real path the chain ends at. Every one counts: a change to an intermediate link
// retargets the chain, and a deleted last hop leaves the chain dangling, where realpath fails.
// The hops resolve by text against each link's directory, so a dangling chain still names its
// deleted file. A regular file outside any symlinked directory has none.
const MAX_SYMLINK_HOPS = 40

function linkedPaths(file, repoRoot) {
    const realRoot = fs.realpathSync(repoRoot)
    const paths = []
    const addRealLocation = (full) => {
        try {
            paths.push(path.relative(realRoot, path.join(fs.realpathSync(path.dirname(full)), path.basename(full))))
        } catch {
            // A deleted directory has no real location; its text path is already in the list.
        }
    }
    let current = path.join(repoRoot, file)
    addRealLocation(current)
    for (let hop = 0; hop < MAX_SYMLINK_HOPS; hop++) {
        let isLink
        try {
            isLink = fs.lstatSync(current).isSymbolicLink()
        } catch {
            break
        }
        if (!isLink) {
            break
        }
        current = path.resolve(path.dirname(current), fs.readlinkSync(current))
        paths.push(path.relative(repoRoot, current))
        addRealLocation(current)
    }
    try {
        paths.push(path.relative(realRoot, fs.realpathSync(current)))
    } catch {
        // The chain dangles: its last hop is the deleted file.
    }
    return [...new Set(paths)].filter((linked) => linked !== file)
}

// Whether a changed path touches a path a file runs through: the path itself, a file under it,
// or a directory above it (a retargeted or deleted directory symlink).
function touchesPath(changed, runPath) {
    return changed === runPath || changed.startsWith(`${runPath}/`) || runPath.startsWith(`${changed}/`)
}

// Runs `hoglint watched` in repoRoot and returns parseWatchedAnswer's { graph, watched }. When uv
// is missing, the run fails or it times out, the graph is null and no product is isolated. Callers
// must treat a null graph as "unknown dependents" and widen the matrix — never as "no dependents",
// which would silently under-test exactly the contract changes this cascade guards.
function runHoglint(repoRoot) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hoglint-'))
    const watchedFile = path.join(dir, 'watched.json')
    try {
        execFileSync(
            'uv',
            // No level has `claimed_by`, so Hoglint needs the level named.
            ['run', '--no-project', HOGLINT_RUN_SCRIPT, 'watched', '--level', 'isolated', '--out', watchedFile],
            { ...EXEC_OPTS, cwd: repoRoot, timeout: HOGLINT_TIMEOUT_MS }
        )
        return parseWatchedAnswer(fs.readFileSync(watchedFile, 'utf-8'))
    } catch (e) {
        console.error(
            `::warning::hoglint watched failed (${e.message}) — no product counts as isolated and the dependent cascade widens to every product`
        )
        return { graph: null, watched: unreadWatchedSets('unavailable') }
    } finally {
        fs.rmSync(dir, { recursive: true, force: true })
    }
}

// The run reads every Python file and takes most of a minute, so its answer is kept per
// process; a second caller gets the same answer, a failure included.
const hoglintByRoot = new Map()

function loadHoglint(repoRoot) {
    if (!hoglintByRoot.has(repoRoot)) {
        hoglintByRoot.set(repoRoot, runHoglint(repoRoot))
    }
    return hoglintByRoot.get(repoRoot)
}

function loadImportGraph(repoRoot = process.cwd()) {
    return loadHoglint(repoRoot).graph
}

function loadWatchedSets(repoRoot = process.cwd()) {
    return loadHoglint(repoRoot).watched
}

// What the selection telemetry records of the run: whether the answer was read, and which.
// Empty when no Hoglint run happened in this process.
function watchedTelemetry(repoRoot = process.cwd()) {
    const answer = hoglintByRoot.get(repoRoot)
    return {
        watched_status: answer ? answer.watched.status : '',
        watched_digest: answer ? answer.watched.digest : null,
    }
}

module.exports = {
    HOGLINT_RUN_SCRIPT,
    PRODUCTS_DIR,
    importDependents,
    linkedPaths,
    loadImportGraph,
    loadWatchedSets,
    moduleToProduct,
    parseWatchedAnswer,
    productOfFile,
    productToModule,
    touchesPath,
    unreadWatchedSets,
    watchedTelemetry,
}
