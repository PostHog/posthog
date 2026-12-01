import { pathToFileURL } from 'node:url'

import {
    API_KEY,
    cell,
    DRY_RUN,
    editWorkflowBlock,
    GITHUB_REPOSITORY,
    GITHUB_SERVER_URL,
    hogql,
    postToSlack,
    PROJECT_ID,
    resolveSlackUsers,
    SLACK_BOT_TOKEN,
} from './weekly-report-common.mjs'

const SLACK_CHANNEL = process.env.SLACK_CHANNEL || 'dev'

const TABLE_SIZE = 15
const TAGGED = 3
const HIDDEN = 'hidden in dry runs'

const KNOWN_BOT_HANDLES = new Set(['posthog-bot', 'dependabot', 'renovate', 'github-actions'])

const PR_COSTS_QUERY = `
    SELECT
        pr_number,
        sumIf(estimated_cost_usd, NOT is_merge_queue) AS author_cost_usd,
        sum(estimated_cost_usd) AS cost_usd
    FROM engineering_analytics_job_costs
    WHERE created_at_raw >= {raw_floor}
        AND created_at >= {date_from}
        AND created_at < {date_to}
        AND repo_owner = {repo_owner}
        AND repo_name = {repo_name}
        AND estimated_cost_usd IS NOT NULL
    GROUP BY pr_number
    LIMIT 1000000`

const PR_AUTHORS_QUERY = `
    SELECT
        number,
        any(JSONExtractString(user, 'login')) AS author_login,
        any(JSONExtractString(user, 'type')) AS author_type
    FROM eng_analyticsgithub_pull_requests
    WHERE number IN {pr_numbers}
    GROUP BY number
    LIMIT 1000000`

function previousMonth(now) {
    const start = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() - 1, 1))
    const end = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), 1))
    const name = start.toLocaleString('en-US', { month: 'long', timeZone: 'UTC' }).toLowerCase()
    return { start, end, name }
}

function queryValues({ start, end }) {
    const [repoOwner, repoName] = GITHUB_REPOSITORY.split('/')
    const floor = new Date(start.getTime() - 24 * 60 * 60 * 1000)
    return {
        raw_floor: floor.toISOString().slice(0, 10),
        date_from: start.toISOString().replace('T', ' ').slice(0, 19),
        date_to: end.toISOString().replace('T', ' ').slice(0, 19),
        repo_owner: repoOwner,
        repo_name: repoName,
    }
}

function isBot(login, type) {
    return type === 'Bot' || login.endsWith('[bot]') || KNOWN_BOT_HANDLES.has(login)
}

async function fetchSpend(month, runHogql = hogql) {
    const prCosts = await runHogql(PR_COSTS_QUERY, queryValues(month))
    let totalUsd = 0
    const authorCostByPr = new Map()
    for (const [prNumber, authorCostUsd, costUsd] of prCosts.results || []) {
        totalUsd += Number(costUsd) || 0
        if (prNumber != null && Number(authorCostUsd) > 0) {
            authorCostByPr.set(Number(prNumber), Number(authorCostUsd))
        }
    }
    if (authorCostByPr.size === 0) {
        return { rows: [], totalUsd }
    }
    const authors = await runHogql(PR_AUTHORS_QUERY, { pr_numbers: [...authorCostByPr.keys()] })
    const byLogin = new Map()
    for (const [prNumber, login, type] of authors.results || []) {
        const costUsd = authorCostByPr.get(Number(prNumber))
        if (!login || costUsd == null) {
            continue
        }
        const row = byLogin.get(login) ?? { login, isBot: isBot(login, type), costUsd: 0, prCount: 0 }
        row.costUsd += costUsd
        row.prCount += 1
        byLogin.set(login, row)
    }
    const rows = [...byLogin.values()].sort((a, b) => b.costUsd - a.costUsd)
    return { rows, totalUsd }
}

function rankSpenders(rows) {
    return {
        people: rows.filter((row) => !row.isBot).slice(0, TABLE_SIZE),
        topBot: rows.find((row) => row.isBot) ?? null,
    }
}

function fmtUsd(amount) {
    return amount >= 1000 ? `$${(amount / 1000).toFixed(1)}k` : `$${Math.round(amount)}`
}

function fmtShare(amount, totalUsd) {
    return totalUsd > 0 ? `${((amount / totalUsd) * 100).toFixed(1)}%` : 'n/a'
}

function mention(person) {
    return person.slackId ? `<@${person.slackId}>` : `<${GITHUB_SERVER_URL}/${person.login}|@${person.login}>`
}

function authorCell(person) {
    const element = person.slackId
        ? { type: 'user', user_id: person.slackId }
        : { type: 'link', url: `${GITHUB_SERVER_URL}/${person.login}`, text: `@${person.login}` }
    return { type: 'rich_text', elements: [{ type: 'rich_text_section', elements: [element] }] }
}

function headline(month, people, topBot, totalUsd, dryRun) {
    const [top, ...runnersUp] = people.slice(0, TAGGED)
    const lines = [`congrats ${mention(top)}, you're ${month.name}'s top CI spender! :tada:`]
    if (dryRun) {
        lines.push(`at ${HIDDEN} of CI spend, or ${HIDDEN} of all CI usage at posthog`)
    } else {
        const outspent = topBot && top.costUsd > topBot.costUsd ? `, you've even surpassed \`${topBot.login}\` PRs` : ''
        lines.push(
            `at ${fmtUsd(top.costUsd)} of CI spend, or ${fmtShare(top.costUsd, totalUsd)} of all CI usage at posthog${outspent}`
        )
    }
    const medals = [':second_place_medal:', ':third_place_medal:']
    if (runnersUp.length > 0) {
        const named = runnersUp.map((person, index) => `${mention(person)} ${medals[index]}`)
        lines.push(`honourable mentions to ${named.join(' and ')}`)
    }
    return lines.join('\n')
}

const TIPS = [
    '_want to avoid topping this list next month?_',
    '• _keep PRs in draft while iterating; drafts run a narrowed CI matrix and skip product tests_',
    '• _batch your pushes, or tell your agent to, as every push is a full CI run_',
    '• _run the tests you touched locally with `hogli test <path>` before you push_',
].join('\n')

function tableRows(people, totalUsd, dryRun) {
    return people
        .slice(0, TABLE_SIZE)
        .map((person, index) => [
            cell(String(index + 1)),
            authorCell(person),
            cell(dryRun ? HIDDEN : fmtUsd(person.costUsd)),
            cell(dryRun ? HIDDEN : fmtShare(person.costUsd, totalUsd)),
            cell(String(person.prCount)),
        ])
}

function buildBlocks(month, people, topBot, totalUsd, { dryRun = DRY_RUN } = {}) {
    const blocks = [
        { type: 'section', text: { type: 'mrkdwn', text: headline(month, people, topBot, totalUsd, dryRun) } },
        { type: 'section', text: { type: 'mrkdwn', text: TIPS } },
        {
            type: 'table',
            column_settings: [
                { align: 'right' },
                { align: 'left' },
                { align: 'right' },
                { align: 'right' },
                { align: 'right' },
            ],
            rows: [
                [cell('#'), cell('author'), cell('CI spend'), cell('share'), cell('PRs')],
                ...tableRows(people, totalUsd, dryRun),
            ],
        },
        {
            type: 'context',
            elements: [
                {
                    type: 'mrkdwn',
                    text: 'Estimated from each job’s runner tier. Every run on a PR counts for its author, except merge-queue runs. Bots are left out.',
                },
            ],
        },
    ]
    const edit = editWorkflowBlock()
    return edit ? [...blocks, edit] : blocks
}

async function withSlackIds(people) {
    try {
        return await resolveSlackUsers(
            people.map((person) => ({ ...person, email: null })),
            undefined,
            { matchSlackUsername: false }
        )
    } catch (err) {
        console.warn(`Slack user lookup failed, using GitHub handles: ${err.message}`)
        return people.map((person) => ({ ...person, slackId: null }))
    }
}

async function main(now = new Date()) {
    if (!PROJECT_ID || !API_KEY) {
        console.warn('POSTHOG_PROJECT_ID or POSTHOG_API_KEY not set. Skipping the report.')
        return
    }
    const month = previousMonth(now)
    const { rows, totalUsd } = await fetchSpend(month)
    const { people, topBot } = rankSpenders(rows)
    if (people.length === 0) {
        throw new Error(`No CI cost for any author in ${month.name}. Check the GitHub source and the job cost view.`)
    }
    const blocks = buildBlocks(month, await withSlackIds(people), topBot, totalUsd)
    if (DRY_RUN) {
        console.info(JSON.stringify(blocks, null, 2))
        return
    }
    if (!SLACK_BOT_TOKEN) {
        throw new Error('SLACK_BOT_TOKEN not set on a run that should post.')
    }
    await postToSlack(blocks, `${month.name}'s top CI spenders`, { channel: SLACK_CHANNEL })
    console.info(`Posted ${month.name}'s CI spenders to ${SLACK_CHANNEL}.`)
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
    main().catch((err) => {
        console.error(err)
        process.exit(1)
    })
}

export { buildBlocks, fetchSpend, previousMonth, PR_AUTHORS_QUERY, PR_COSTS_QUERY, queryValues, rankSpenders }
