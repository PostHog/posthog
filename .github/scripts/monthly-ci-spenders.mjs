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
const PULL_REQUESTS_TABLE = process.env.ENG_ANALYTICS_PULL_REQUESTS_TABLE || 'eng_analyticsgithub_pull_requests'

const TABLE_SIZE = 15
const TAGGED = 3
const HIDDEN = 'hidden in dry runs'

const KNOWN_BOT_HANDLES = ['posthog-bot', 'dependabot', 'renovate', 'github-actions']

const AUTHOR_COSTS_QUERY = `
    SELECT
        pr.author_login AS author_login,
        pr.author_type = 'Bot' OR pr.author_login LIKE '%[bot]' OR pr.author_login IN {known_bots} AS is_bot,
        sum(c.estimated_cost_usd) AS cost_usd,
        uniq(c.pr_number) AS pr_count
    FROM engineering_analytics_job_costs AS c
    INNER JOIN (
        SELECT
            number,
            any(JSONExtractString(user, 'login')) AS author_login,
            any(JSONExtractString(user, 'type')) AS author_type
        FROM ${PULL_REQUESTS_TABLE}
        GROUP BY number
    ) AS pr ON c.pr_number = pr.number
    WHERE c.created_at_raw >= {raw_floor}
        AND c.created_at >= {date_from}
        AND c.created_at < {date_to}
        AND c.repo_owner = {repo_owner}
        AND c.repo_name = {repo_name}
        AND c.estimated_cost_usd IS NOT NULL
    GROUP BY author_login, is_bot
    ORDER BY cost_usd DESC
    LIMIT 500`

const TOTAL_COST_QUERY = `
    SELECT sum(estimated_cost_usd) AS cost_usd
    FROM engineering_analytics_job_costs
    WHERE created_at_raw >= {raw_floor}
        AND created_at >= {date_from}
        AND created_at < {date_to}
        AND repo_owner = {repo_owner}
        AND repo_name = {repo_name}
        AND estimated_cost_usd IS NOT NULL`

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
        known_bots: KNOWN_BOT_HANDLES,
    }
}

async function fetchSpend(month, runHogql = hogql) {
    const values = queryValues(month)
    const [authors, total] = await Promise.all([
        runHogql(AUTHOR_COSTS_QUERY, values),
        runHogql(TOTAL_COST_QUERY, values),
    ])
    const rows = (authors.results || []).map(([login, isBot, costUsd, prCount]) => ({
        login,
        isBot: Boolean(isBot),
        costUsd: Number(costUsd) || 0,
        prCount: Number(prCount) || 0,
    }))
    return { rows, totalUsd: Number(total.results?.[0]?.[0]) || 0 }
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

function headline(month, people, topBot, totalUsd) {
    const [top, ...runnersUp] = people.slice(0, TAGGED)
    const lines = [`congrats ${mention(top)}, you're ${month.name}'s top CI spender! :tada:`]
    if (DRY_RUN) {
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

function tableRows(people, totalUsd) {
    return people
        .slice(0, TABLE_SIZE)
        .map((person, index) => [
            cell(String(index + 1)),
            authorCell(person),
            cell(DRY_RUN ? HIDDEN : fmtUsd(person.costUsd)),
            cell(DRY_RUN ? HIDDEN : fmtShare(person.costUsd, totalUsd)),
            cell(String(person.prCount)),
        ])
}

function buildBlocks(month, people, topBot, totalUsd) {
    const blocks = [
        { type: 'section', text: { type: 'mrkdwn', text: headline(month, people, topBot, totalUsd) } },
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
                ...tableRows(people, totalUsd),
            ],
        },
        {
            type: 'context',
            elements: [
                {
                    type: 'mrkdwn',
                    text: 'Estimated from each job’s runner tier. Every run on a PR counts for its author, merge-queue runs included. Bots are left out.',
                },
            ],
        },
    ]
    const edit = editWorkflowBlock()
    return edit ? [...blocks, edit] : blocks
}

async function withSlackIds(people) {
    try {
        return await resolveSlackUsers(people.map((person) => ({ ...person, email: null })))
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
    const humans = rows.filter((row) => !row.isBot)
    if (humans.length === 0) {
        throw new Error(`No CI cost for any author in ${month.name}. Check the GitHub source and the job cost view.`)
    }
    const topBot = rows.find((row) => row.isBot) ?? null
    const people = await withSlackIds(humans.slice(0, TABLE_SIZE))
    const blocks = buildBlocks(month, people, topBot, totalUsd)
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

export { AUTHOR_COSTS_QUERY, buildBlocks, fetchSpend, previousMonth }
