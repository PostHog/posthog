import assert from 'node:assert/strict'
import { describe, it } from 'node:test'

import { buildBlocks, fetchSpend, previousMonth } from './monthly-ci-spenders.mjs'

const person = (login, costUsd, slackId = null) => ({ login, isBot: false, costUsd, prCount: 10, slackId })

describe('monthly CI spenders', () => {
    it('reads the whole previous UTC month, across a year boundary', async () => {
        const calls = []
        const fakeHogql = async (query, values) => {
            calls.push(values)
            return query.includes('GROUP BY author_login')
                ? {
                      results: [
                          ['posthog[bot]', 1, 900, 40],
                          ['ada', 0, 1200.4, 12],
                      ],
                  }
                : { results: [[4000]] }
        }

        const month = previousMonth(new Date('2027-01-01T13:00:00Z'))
        const spend = await fetchSpend(month, fakeHogql)

        assert.equal(month.name, 'december')
        for (const values of calls) {
            assert.equal(values.date_from, '2026-12-01 00:00:00')
            assert.equal(values.date_to, '2027-01-01 00:00:00')
            assert.equal(values.raw_floor, '2026-11-30')
            assert.equal(values.repo_owner, 'PostHog')
            assert.equal(values.repo_name, 'posthog')
        }
        assert.deepEqual(spend, {
            rows: [
                { login: 'posthog[bot]', isBot: true, costUsd: 900, prCount: 40 },
                { login: 'ada', isBot: false, costUsd: 1200.4, prCount: 12 },
            ],
            totalUsd: 4000,
        })
    })

    it('tags the top three and tables at most fifteen people', () => {
        const people = [
            person('ada', 6400, 'U1'),
            person('grace', 3700),
            person('linus', 3200, 'U3'),
            ...Array.from({ length: 14 }, (_, i) => person(`dev${i}`, 100 - i)),
        ]
        const topBot = { login: 'posthog[bot]', isBot: true, costUsd: 3000, prCount: 900 }

        const blocks = buildBlocks(previousMonth(new Date('2026-12-01T13:00:00Z')), people, topBot, 100000)
        const headline = blocks[0].text.text
        const table = blocks.find((block) => block.type === 'table')

        assert.match(headline, /congrats <@U1>, you're november's top CI spender!/)
        assert.match(
            headline,
            /at \$6\.4k of CI spend, or 6\.4% of all CI usage at posthog, you've even surpassed `posthog\[bot\]` PRs/
        )
        assert.match(
            headline,
            /honourable mentions to <https:\/\/github\.com\/grace\|@grace> :second_place_medal: and <@U3> :third_place_medal:/
        )
        assert.equal(table.rows.length, 1 + 15)
        assert.deepEqual(table.rows[1][1].elements[0].elements[0], { type: 'user', user_id: 'U1' })
        assert.deepEqual(table.rows[2][1].elements[0].elements[0], {
            type: 'link',
            url: 'https://github.com/grace',
            text: '@grace',
        })
    })
})
