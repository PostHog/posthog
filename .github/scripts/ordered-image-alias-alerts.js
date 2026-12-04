const { setTimeout: sleep } = require('node:timers/promises')

const FIRST_ATTEMPT = 1
const INITIAL_FAILURES = 3
const REPEAT_INTERVAL = 10
const RUNS_PER_PAGE = 100
const HISTORY_PAGES = 10
const MAX_RUN_DURATION_MS = 6 * 60 * 60 * 1000
const STALE_INDEX_RETRY_MS = 2000
const SLACK_CHANNEL = 'C0B11J29GP9'
const BLOCKED_CHANNELS_PREFIX = 'Shared-image channels blocked (inspect publication evidence): '
const ANNOTATIONS_PER_PAGE = 50
const ANNOTATIONS_TIMEOUT_MS = 10_000
const MAX_NAMED_CHANNELS = 10
const CHANNEL_NAME = /^[a-z0-9._/-]{1,320}$/

const ALIAS_JOB = 'Publish ordered image alias'
const aliasConsequence = (image, deploys = 'deploys') =>
    `A missing or unverified ordered alias can leave Kargo without Freight for ${image}, so ${deploys} stay on the previous build.`
const LANES = {
    'Container Images CD': [
        { job: ALIAS_JOB, image: 'PostHog', consequence: aliasConsequence('the PostHog image') },
        {
            job: 'Publish eligible shared-image channels',
            image: 'PostHog shared-image channels',
            blockedChannelsPrefix: BLOCKED_CHANNELS_PREFIX,
            consequence:
                'Shared-image channel publication did not complete cleanly. Workers on channels that were not verified may remain on their previous image. Check the linked run for the failure and any channel results.',
        },
    ],
    'Build and deploy node container image': [
        { job: ALIAS_JOB, image: 'Node.js', consequence: aliasConsequence('the Node.js image') },
    ],
    'Build and deploy rust container images': ['ghcr', 'ecr'].map((registry) => ({
        job: `publish ordered image aliases (${registry})`,
        image: `Rust (${registry})`,
        consequence: aliasConsequence(`the Rust images in ${registry.toUpperCase()}`, 'deploys using that registry'),
    })),
    'Credentials Service Container Image CD': [
        {
            job: ALIAS_JOB,
            image: 'Credentials service',
            consequence: aliasConsequence('the credentials service image in the affected registry', 'deploys using that registry'),
        },
    ],
    'LLM Analytics Container Image CD': [
        {
            job: ALIAS_JOB,
            image: 'LLM analytics',
            consequence:
                'Ordered image alias publication did not complete cleanly for the LLM analytics image. Workers promoted by ordered tag may remain on their previous image. Check the linked run for the failure.',
        },
    ],
    'MCP Container Image CD': [
        {
            job: ALIAS_JOB,
            image: 'MCP',
            consequence:
                'Ordered image alias publication did not complete cleanly for the MCP image. Services promoted by ordered tag may remain on their previous image. Check the linked run for the failure.',
        },
    ],
    'Agent Proxy Container Image CD': [
        {
            job: ALIAS_JOB,
            image: 'Agent proxy',
            consequence:
                'Ordered image alias publication did not complete cleanly for the agent proxy image. Services promoted by ordered tag may remain on their previous image. Check the linked run for the failure.',
        },
    ],
    'AEO Container Image CD': [
        {
            job: ALIAS_JOB,
            image: 'AEO',
            consequence:
                'Ordered image alias publication did not complete cleanly for the AEO image. Workers promoted by ordered tag may remain on their previous image. Check the linked run for the failure.',
        },
    ],
}

function jobConclusion(job) {
    if (job?.conclusion === 'timed_out') {
        return 'failure'
    }
    if (job?.conclusion === 'success' || job?.conclusion === 'failure') {
        return job.conclusion
    }
}

function laneConclusion(jobs, jobName) {
    return jobConclusion(jobs.find((job) => job.name === jobName))
}

function parseBlockedChannels(annotations, prefix) {
    const match = annotations.find((annotation) => annotation.message.startsWith(prefix))
    if (!match) {
        return
    }
    const names = match.message.slice(prefix.length).split(', ')
    return names.every((name) => CHANNEL_NAME.test(name)) ? names : null
}

function formatChannelList(names) {
    const shown = names.slice(0, MAX_NAMED_CHANNELS)
    const remaining = names.length - shown.length
    return remaining > 0 ? `${shown.join(', ')} (+${remaining} more)` : shown.join(', ')
}

async function readBlockedChannels(checks, coordinates, jobId, prefix, timeoutSignal, warn) {
    const signal = timeoutSignal(ANNOTATIONS_TIMEOUT_MS)
    const logWarning = (reason) => warn(`Could not read annotations for job ${jobId} (${reason})`)
    try {
        const { data } = await checks.listAnnotations({
            ...coordinates,
            check_run_id: jobId,
            per_page: ANNOTATIONS_PER_PAGE,
            request: { signal },
        })
        const blocked = parseBlockedChannels(data, prefix)
        if (blocked === null) {
            logWarning('malformed')
        }
        return blocked ?? null
    } catch (error) {
        const reason = signal.aborted
            ? signal.reason?.name || 'TimeoutError'
            : error?.response?.status != null
              ? `HTTP ${error.response.status}`
              : error?.name || 'Error'
        logWarning(reason)
        return null
    }
}

async function streakMessages({ run, jobs }, olderRuns, readAnnotations) {
    const pending = (LANES[run.name] ?? []).flatMap((lane) => {
        const job = jobs.find((entry) => entry.name === lane.job)
        const conclusion = jobConclusion(job)
        if (!conclusion) {
            return []
        }
        return [
            {
                ...lane,
                jobId: job.id,
                conclusion,
                count: conclusion === 'failure' ? 1 : 0,
                firstFailure: run,
                settled: false,
            },
        ]
    })
    const messages = []
    if (!pending.length) {
        return messages
    }

    for await (const older of olderRuns) {
        for (const streak of pending) {
            if (streak.settled) {
                continue
            }
            const conclusion = older && laneConclusion(older.jobs, streak.job)
            if (!older || conclusion === 'success') {
                streak.settled = true
            } else if (conclusion === 'failure') {
                streak.count++
                streak.firstFailure = older.run
                if (streak.conclusion === 'success' && streak.count === INITIAL_FAILURES) {
                    streak.settled = true
                }
            }
        }
        if (pending.every((streak) => streak.settled)) {
            break
        }
    }

    for (const { image, job, jobId, consequence, blockedChannelsPrefix, conclusion, count, firstFailure, settled } of pending) {
        if (count < INITIAL_FAILURES) {
            continue
        }
        const lane = `${image} (${run.name})`
        if (conclusion === 'success') {
            messages.push(`${job} for ${lane} succeeded after at least ${INITIAL_FAILURES} consecutive failures (<${run.html_url}|successful run>).`)
        } else if (settled && (count - INITIAL_FAILURES) % REPEAT_INTERVAL === 0) {
            const blocked = blockedChannelsPrefix ? await readAnnotations(jobId, blockedChannelsPrefix) : null
            const detail = blocked ? `\nBlocked channels: ${formatChannelList(blocked)}` : ''
            messages.push(
                `${lane} failed in ${count} consecutive runs (<${run.html_url}|newest failure>, <${firstFailure.html_url}|first failure>). ${consequence}${detail}`
            )
        }
    }
    return messages
}

function newestFirst(a, b) {
    return Date.parse(b.updated_at) - Date.parse(a.updated_at) || b.id - a.id
}

async function firstAttemptRun(actions, coordinates, run) {
    if (run.run_attempt > FIRST_ATTEMPT) {
        const { data } = await actions.getWorkflowRunAttempt({
            ...coordinates,
            run_id: run.id,
            attempt_number: FIRST_ATTEMPT,
        })
        return { ...data, jobsAttempt: FIRST_ATTEMPT }
    }
    return run
}

async function* loadOlderRuns(actions, coordinates, trigger, readJobs, delay) {
    const readPage = async (page) => {
        const { data } = await actions.listWorkflowRuns({
            ...coordinates,
            workflow_id: trigger.workflow_id,
            branch: 'master',
            event: 'push',
            status: 'completed',
            created: `<=${trigger.updated_at}`,
            per_page: RUNS_PER_PAGE,
            page,
        })
        return data.workflow_runs
    }

    const seen = new Set([trigger.id])
    const waiting = new Set()
    let oldestFetchedCreation = Infinity
    for (let page = 1; page <= HISTORY_PAGES; page++) {
        let runs = await readPage(page)
        if (page === 1 && !runs.some((run) => run.id === trigger.id)) {
            await delay(STALE_INDEX_RETRY_MS)
            runs = await readPage(page)
            if (!runs.some((run) => run.id === trigger.id)) {
                throw new Error(`Stale Actions history: run ${trigger.id} is missing from the first page`)
            }
        }

        for (const listedRun of runs) {
            oldestFetchedCreation = Math.min(oldestFetchedCreation, Date.parse(listedRun.created_at))
            if (seen.has(listedRun.id)) {
                continue
            }
            seen.add(listedRun.id)
            const run = await firstAttemptRun(actions, coordinates, listedRun)
            if (newestFirst(run, trigger) > 0) {
                waiting.add(run)
            }
        }

        const exhausted = runs.length < RUNS_PER_PAGE
        const latestUnreadCompletion = exhausted ? -Infinity : oldestFetchedCreation + MAX_RUN_DURATION_MS
        const ready = []
        for (const run of waiting) {
            if (Date.parse(run.updated_at) > latestUnreadCompletion) {
                waiting.delete(run)
                ready.push(run)
            }
        }
        for (const run of ready.sort(newestFirst)) {
            yield { run, jobs: await readJobs(run) }
        }
        if (exhausted) {
            yield null
            return
        }
    }
}

module.exports = async (
    { context, github },
    {
        fetch: send = fetch,
        token = process.env.SLACK_BOT_TOKEN,
        delay = sleep,
        timeoutSignal = (ms) => AbortSignal.timeout(ms),
        warn = console.warn,
    } = {}
) => {
    const run = context.payload.workflow_run
    if (run.run_attempt !== FIRST_ATTEMPT) {
        return
    }

    const actions = github.rest.actions
    const checks = github.rest.checks
    const coordinates = context.repo
    const readJobs = async ({ id, jobsAttempt }) => {
        const jobs = []
        const perPage = 100
        const method = jobsAttempt ? 'listJobsForWorkflowRunAttempt' : 'listJobsForWorkflowRun'
        const params = { ...coordinates, run_id: id, per_page: perPage }
        if (jobsAttempt) {
            params.attempt_number = jobsAttempt
        }
        for (let page = 1; ; page++) {
            const { data } = await actions[method]({ ...params, page })
            jobs.push(...data.jobs)
            if (data.jobs.length < perPage || jobs.length >= data.total_count) {
                return jobs
            }
        }
    }
    const jobs = await readJobs({ ...run, jobsAttempt: FIRST_ATTEMPT })
    const readAnnotations = (jobId, prefix) => readBlockedChannels(checks, coordinates, jobId, prefix, timeoutSignal, warn)
    const messages = await streakMessages({ run, jobs }, loadOlderRuns(actions, coordinates, run, readJobs, delay), readAnnotations)
    if (!messages.length) {
        return
    }
    if (!token) {
        throw new Error('Slack bot token is missing')
    }
    const result = await send('https://slack.com/api/chat.postMessage', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json; charset=utf-8', Authorization: `Bearer ${token}` },
        body: JSON.stringify({ channel: SLACK_CHANNEL, text: messages.join('\n'), unfurl_links: false, unfurl_media: false }),
    })
    if (!result.ok) {
        throw new Error(`Slack chat.postMessage failed with HTTP ${result.status}`)
    }
    const data = await result.json()
    if (!data.ok) {
        throw new Error(`Slack chat.postMessage failed: ${data.error}`)
    }
}

module.exports.LANES = LANES
