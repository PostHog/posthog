// Polls GitHub's /rate_limit endpoint and emits one PostHog event per resource.
//
// The default github-script auth is the workflow's $GITHUB_TOKEN, so the snapshot
// reflects this repository's per-repo bucket — the slice that GitHub's org-level
// API Insights dashboard does not surface (search, graphql, code_search included
// for parity even though they have separate buckets).
//
// /rate_limit calls themselves do not consume the budget they observe, so this
// monitor is safe to run on a tight cron without distorting its own measurement.

const { randomUUID } = require('crypto')

const CAPTURE_URL = 'https://us.i.posthog.com/i/v1/analytics/events'
const SDK_INFO = 'posthog-ci-rate-limit-monitor/1.0'
// One request per resource, so this keeps the run inside timeout-minutes.
const CAPTURE_TIMEOUT_MS = 5000
const EVENT_NAME = 'github_rate_limit_observed'
const MINT_FAILURE_EVENT_NAME = 'github_app_token_mint_failed'
const DEFAULT_SOURCE = 'github_token'

async function captureEvent({ fetchImpl, posthogToken, event, distinctId, properties, timestamp }) {
    const uuid = randomUUID()
    const sentAt = new Date().toISOString()
    const res = await fetchImpl(CAPTURE_URL, {
        method: 'POST',
        headers: {
            Authorization: `Bearer ${posthogToken}`,
            'Content-Type': 'application/json',
            'User-Agent': SDK_INFO,
            'PostHog-Sdk-Info': SDK_INFO,
            'PostHog-Attempt': '1',
            'PostHog-Request-Id': randomUUID(),
            'PostHog-Request-Timestamp': sentAt,
        },
        body: JSON.stringify({
            created_at: sentAt,
            batch: [{ event, uuid, distinct_id: distinctId, timestamp, properties }],
        }),
        signal: AbortSignal.timeout(CAPTURE_TIMEOUT_MS),
    })
    if (!res.ok) {
        const body = await res.text().catch(() => '')
        throw new Error(`capture ${res.status}: ${body.slice(0, 200)}`)
    }
    // Capture answers with one result per event, so a missing or unreadable result leaves delivery unconfirmed.
    let outcome
    try {
        outcome = (await res.json())?.results?.[uuid]
    } catch {
        throw new Error('capture unconfirmed (unreadable response)')
    }
    if (outcome?.result === 'ok' || outcome?.result === 'warning') {
        return
    }
    if (!outcome) {
        throw new Error('capture unconfirmed (no result for the event)')
    }
    const result = outcome.result === 'drop' || outcome.result === 'retry' ? outcome.result : 'unrecognized'
    const details = typeof outcome.details === 'string' && /^[a-z0-9_]{1,80}$/.test(outcome.details) ? outcome.details : 'no details'
    throw new Error(`capture ${result} (${details})`)
}

// The workflow runs on every PR open/synchronize and master push, so each sample
// can be attributed to the event that triggered it. Capturing that context turns
// the aggregate /rate_limit series into a per-trigger breakdown downstream in
// PostHog — which event types and PR sizes precede the steepest core burn.
function buildTrigger(context) {
    const payload = context.payload || {}
    const pr = payload.pull_request || null
    const num = (value) => (typeof value === 'number' ? value : null)
    // PR head refs are short (`feature/foo`); push refs are qualified
    // (`refs/heads/master`). Normalize to the short form so the column is uniform.
    const ref = pr?.head?.ref ?? payload.ref ?? null
    return {
        trigger_event: context.eventName || null,
        trigger_action: payload.action || null,
        head_ref: ref ? ref.replace(/^refs\/heads\//, '') : null,
        pr_number: num(pr?.number),
        pr_author: pr?.user?.login ?? null,
        pr_changed_files: num(pr?.changed_files),
        pr_additions: num(pr?.additions),
        pr_deletions: num(pr?.deletions),
    }
}

// `source` identifies which rate-limit bucket the snapshot came from: the
// per-repo default GITHUB_TOKEN (30k/hr core on this repo), or a dedicated
// GitHub App installation bucket (e.g. posthog-devex-general, the setup-action
// offload bucket, 15k/hr). The buckets are independent, so downstream they're
// a per-bucket time series.
function buildProperties({ resource, snapshot, observedAt, observedAtSeconds, repo, runId, trigger, source = DEFAULT_SOURCE }) {
    const used = typeof snapshot.used === 'number' ? snapshot.used : snapshot.limit - snapshot.remaining
    const utilization = snapshot.limit > 0 ? used / snapshot.limit : 0
    return {
        repo,
        resource,
        used,
        remaining: snapshot.remaining,
        limit: snapshot.limit,
        utilization,
        reset_at: new Date(snapshot.reset * 1000).toISOString(),
        reset_in_seconds: Math.max(0, snapshot.reset - observedAtSeconds),
        source,
        observed_at: observedAt,
        workflow_run_id: runId || null,
        ...trigger,
    }
}

// Every App-token mint in the workflows is `continue-on-error`, and every
// consumer reads `steps.<mint>.outputs.token || github.token`. That combination
// degrades silently: a broken App credential leaves the run green while the
// bucket's entire call volume moves onto the shared per-repo GITHUB_TOKEN — a
// whole matrix's worth of stampede that only shows up downstream as an
// unexplained burn. Emitting the failure makes the fallback alertable.
async function reportMintFailures({ context, core }, { mints, now: _now, fetch: _fetch } = {}) {
    const posthogToken = process.env.POSTHOG_DEVEX_PROJECT_API_TOKEN
    if (!posthogToken) {
        core.warning('POSTHOG_DEVEX_PROJECT_API_TOKEN not set; nothing to emit')
        core.setOutput('mint_failures', '0')
        return []
    }

    const fetchImpl = _fetch || fetch
    const observedAt = (_now ? _now() : new Date()).toISOString()
    const repo = `${context.repo.owner}/${context.repo.repo}`
    // An App whose secrets aren't configured yet is a deliberate no-op, not a
    // failure — only a configured App that handed back no token is broken.
    const failed = (mints || []).filter((mint) => mint.configured && !mint.minted)

    for (const { source } of failed) {
        core.warning(`App token mint failed for ${source}; its callers fell back to the shared GITHUB_TOKEN bucket`)
        try {
            await captureEvent({
                fetchImpl,
                posthogToken,
                event: MINT_FAILURE_EVENT_NAME,
                distinctId: repo,
                properties: {
                    repo,
                    source,
                    observed_at: observedAt,
                    workflow_run_id: process.env.GITHUB_RUN_ID || null,
                },
                timestamp: observedAt,
            })
        } catch (err) {
            core.warning(`Failed to emit mint failure for ${source}: ${err.message}`)
        }
    }

    core.info(`${failed.length} App token mint failure(s)`)
    core.setOutput('mint_failures', String(failed.length))
    return failed.map(({ source }) => source)
}

// Depot CI's ambient installation token reads zero usage from /rate_limit, while the
// x-ratelimit-* headers on any real response carry the bucket's true count. This probe
// costs one request. Depot hands out tokens from more than one installation, so the
// installation's repositories tell its buckets apart downstream.
async function readCoreFromHeaders(github) {
    let response
    try {
        response = await github.request('GET /installation/repositories', { per_page: 100 })
    } catch (err) {
        // A spent bucket answers 403 and still sends the headers, which is the reading that matters most.
        if (!err.response?.headers) {
            throw err
        }
        response = err.response
    }
    const header = (name) => Number(response.headers[name])
    const repositories = (response.data?.repositories || []).map((repository) => repository.full_name).sort()
    return {
        snapshot: {
            limit: header('x-ratelimit-limit'),
            remaining: header('x-ratelimit-remaining'),
            used: header('x-ratelimit-used'),
            reset: header('x-ratelimit-reset'),
        },
        installationRepositories: repositories.length ? repositories.join(',') : null,
    }
}

module.exports = async ({ github, context, core }, { now: _now, fetch: _fetch, source: _source, probe } = {}) => {
    const source = _source || DEFAULT_SOURCE
    const fetchImpl = _fetch || fetch
    const observedAtDate = _now ? _now() : new Date()
    const observedAt = observedAtDate.toISOString()
    const observedAtSeconds = Math.floor(observedAtDate.getTime() / 1000)
    const repo = `${context.repo.owner}/${context.repo.repo}`
    const runId = process.env.GITHUB_RUN_ID || null
    const trigger = buildTrigger(context)

    const posthogToken = process.env.POSTHOG_DEVEX_PROJECT_API_TOKEN
    if (!posthogToken) {
        core.warning('POSTHOG_DEVEX_PROJECT_API_TOKEN not set; nothing to emit')
        core.setOutput('emitted', '0')
        core.setOutput('failures', '0')
        return
    }

    let resources
    let extra = {}
    if (probe === 'headers') {
        const { snapshot, installationRepositories } = await readCoreFromHeaders(github)
        resources = { core: snapshot }
        extra = { installation_repositories: installationRepositories }
    } else {
        const { data } = await github.rest.rateLimit.get()
        resources = data?.resources || {}
    }

    let emitted = 0
    let failures = 0
    for (const [resource, snapshot] of Object.entries(resources)) {
        if (!snapshot || !Number.isFinite(snapshot.limit) || !Number.isFinite(snapshot.remaining)) {continue}
        const properties = {
            ...buildProperties({ resource, snapshot, observedAt, observedAtSeconds, repo, runId, trigger, source }),
            ...extra,
        }
        core.info(`[${source}] ${resource}: ${properties.remaining}/${properties.limit} remaining (resets ${properties.reset_at})`)
        try {
            await captureEvent({
                fetchImpl,
                posthogToken,
                event: EVENT_NAME,
                distinctId: repo,
                properties,
                timestamp: observedAt,
            })
            emitted++
        } catch (err) {
            failures++
            core.warning(`Failed to emit ${resource}: ${err.message}`)
        }
    }

    core.info(`Emitted ${emitted} event(s); ${failures} failure(s)`)
    core.setOutput('emitted', String(emitted))
    core.setOutput('failures', String(failures))
}

module.exports.buildProperties = buildProperties
module.exports.buildTrigger = buildTrigger
module.exports.captureEvent = captureEvent
module.exports.reportMintFailures = reportMintFailures
