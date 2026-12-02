#!/usr/bin/env node

import { spawnSync } from 'node:child_process'

export function labelAddedAfterEvent(labeledAt, eventUpdatedAt) {
    const event = Date.parse(eventUpdatedAt)
    return labeledAt.some((time) => Date.parse(time) >= event)
}

function gh(args) {
    return spawnSync('gh', args, { encoding: 'utf-8' })
}

export function removeFullRunLabel({ repository, prNumber, label, eventUpdatedAt }) {
    const events = gh([
        'api',
        '--paginate',
        `repos/${repository}/issues/${prNumber}/events?per_page=100`,
        '--jq',
        `.[] | select(.event == "labeled" and .label.name == "${label}") | .created_at`,
    ])
    if (events.status === 0) {
        const labeledAt = events.stdout.split('\n').filter(Boolean)
        if (labelAddedAfterEvent(labeledAt, eventUpdatedAt)) {
            return `Kept ${label}: someone added it again after the event this run reads, so the next push runs in full.`
        }
    } else {
        console.log(events.stderr.trim())
        console.log(`Could not read when ${label} was added, so it is removed without that check.`)
    }

    const removal = gh(['api', '--method', 'DELETE', `repos/${repository}/issues/${prNumber}/labels/${label}`, '--silent'])
    if (removal.status === 0) {
        return `Removed ${label}. This run still runs in full. Add the label again to force another full run.`
    }
    if (removal.stderr.includes('HTTP 404')) {
        return `${label} is already gone. An earlier run of this pull request removed it.`
    }
    console.log(removal.stderr.trim())
    return `::warning::Could not remove the ${label} label. Later pushes keep running in full until it is removed.`
}

if (import.meta.url === `file://${process.argv[1]}`) {
    console.log(
        removeFullRunLabel({
            repository: process.env.GITHUB_REPOSITORY,
            prNumber: process.env.PR_NUMBER,
            label: process.env.LABEL,
            eventUpdatedAt: process.env.EVENT_UPDATED_AT,
        })
    )
}
