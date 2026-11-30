import assert from 'node:assert/strict'
import { describe, it } from 'node:test'

process.env.GITHUB_REPOSITORY = 'PostHog/posthog'
process.env.GITHUB_SERVER_URL = 'https://github.com'
delete process.env.DRY_RUN

const { buildBlocks, fetchSpend, previousMonth, PR_AUTHORS_QUERY, PR_COSTS_QUERY, queryValues, rankSpenders } =
    await import('./monthly-ci-spenders.mjs')

const NOVEMBER = previousMonth(new Date('2026-12-01T14:00:00Z'))
const person = (login, costUsd, slackId = null) => ({ login, isBot: false, costUsd, prCount: 10, slackId })
const bot = (login, costUsd) => ({ login, isBot: true, costUsd, prCount: 10 })

describe('monthly CI spenders', () => {
    it('sums each author over the previous UTC month, leaving merge-queue spend in the total only', async () => {
        const calls = new Map()
        const fakeHogql = async (query, values) => {
            calls.set(query, values)
            if (query === PR_COSTS_QUERY) {
                return {
                    results: [
                        [1, 100, 120],
                        [2, 50, 50],
                        [3, 80, 80],
                        [4, 0, 40],
                        [5, 10, 10],
                        [null, 30, 30],
                    ],
                }
            }
            return {
                results: [
                    [1, 'ada', 'User'],
                    [2, 'ada', 'User'],
                    [3, 'posthog[bot]', 'Bot'],
                    [5, 'dependabot', 'User'],
                ],
            }
        }

        const spend = await fetchSpend(previousMonth(new Date('2027-01-01T13:00:00Z')), fakeHogql)

        assert.deepEqual(calls.get(PR_COSTS_QUERY), {
            raw_floor: '2026-11-30',
            date_from: '2026-12-01 00:00:00',
            date_to: '2027-01-01 00:00:00',
            repo_owner: 'PostHog',
            repo_name: 'posthog',
        })
        assert.deepEqual(calls.get(PR_AUTHORS_QUERY), { pr_numbers: [1, 2, 3, 5] })
        assert.deepEqual(spend, {
            rows: [
                { login: 'ada', isBot: false, costUsd: 150, prCount: 2 },
                { login: 'posthog[bot]', isBot: true, costUsd: 80, prCount: 1 },
                { login: 'dependabot', isBot: true, costUsd: 10, prCount: 1 },
            ],
            totalUsd: 330,
        })
    })

    it('binds every placeholder in the cost query', () => {
        const placeholders = [...PR_COSTS_QUERY.matchAll(/\{(\w+)\}/g)].map((match) => match[1])
        assert.deepEqual(new Set(placeholders), new Set(Object.keys(queryValues(NOVEMBER))))
    })

    it('ranks the top fifteen people, tags three, and keeps bots out of the table', () => {
        const rows = [
            bot('posthog[bot]', 9000),
            person('ada', 6400),
            person('grace', 3700),
            person('linus', 3200),
            ...Array.from({ length: 14 }, (_, i) => person(`dev${i}`, 100 - i)),
        ]

        const { people, topBot } = rankSpenders(rows)
        people[0].slackId = 'U1'
        const blocks = buildBlocks(NOVEMBER, people, topBot, 100000)
        const table = blocks.find((block) => block.type === 'table')

        assert.equal(topBot.login, 'posthog[bot]')
        assert.match(
            blocks[0].text.text,
            /congrats <@U1>, you're november's top CI spender![^]*honourable mentions to <https:\/\/github\.com\/grace\|@grace> :second_place_medal: and <https:\/\/github\.com\/linus\|@linus> :third_place_medal:/
        )
        assert.equal(table.rows.length, 1 + 15)
        assert.deepEqual(table.rows[1][1].elements[0].elements[0], { type: 'user', user_id: 'U1' })
        assert.ok(!JSON.stringify(table.rows).includes('posthog[bot]'))
    })

    const headlineCases = [
        {
            name: 'claims the top bot only when the top person outspent it',
            people: [person('ada', 6400)],
            topBot: bot('posthog[bot]', 3000),
            totalUsd: 100000,
            line: "at $6.4k of CI spend, or 6.4% of all CI usage at posthog, you've even surpassed `posthog[bot]` PRs",
        },
        {
            name: 'leaves the bot out when the bot spent more',
            people: [person('ada', 6400)],
            topBot: bot('posthog[bot]', 9000),
            totalUsd: 100000,
            line: 'at $6.4k of CI spend, or 6.4% of all CI usage at posthog',
        },
        {
            name: 'reads n/a when there is no total',
            people: [person('ada', 640)],
            topBot: null,
            totalUsd: 0,
            line: 'at $640 of CI spend, or n/a of all CI usage at posthog',
        },
    ]
    for (const { name, people, topBot, totalUsd, line } of headlineCases) {
        it(`headline ${name}`, () => {
            const lines = buildBlocks(NOVEMBER, people, topBot, totalUsd)[0].text.text.split('\n')
            assert.equal(lines[1], line)
            assert.equal(lines.length, 2)
        })
    }

    it('hides every dollar amount and share in a dry run', () => {
        const blocks = buildBlocks(NOVEMBER, [person('ada', 6400), person('grace', 3700)], null, 100000, {
            dryRun: true,
        })
        const text = JSON.stringify(blocks)

        assert.ok(!/\$\d/.test(text))
        assert.ok(!/\d%/.test(text))
        assert.ok(text.includes('hidden in dry runs'))
    })
})
