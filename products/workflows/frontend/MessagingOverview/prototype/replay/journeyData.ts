// PROTOTYPE (throwaway): what one email led to, from send to the session after the click. The send, open and click
// come from the real email log. The pages, the outcome and the session are invented per send, because nothing
// joins a click to a session yet, so every screen that shows them says "Preview data".
import { useValues } from 'kea'
import { useEffect, useState } from 'react'

import { dayjs } from 'lib/dayjs'
import { teamLogic } from 'scenes/teamLogic'

import { sessionRecordingsList } from 'products/session_replay/frontend/generated/api'

export interface JourneyInput {
    /** The send's message id, or a sample id when the journey is invented. */
    sendId: string
    recipient: string
    messageName: string
    sentAt: string
    sendingDomain: string
    opened: boolean
    clicked: boolean
    /** True when the send itself is invented, such as on a project with no clicked email yet. */
    sample: boolean
}

export type JourneyStepKind = 'sent' | 'opened' | 'clicked' | 'page' | 'converted' | 'dropped'

export interface JourneyStep {
    at: string
    kind: JourneyStepKind
    label: string
    /** Seconds into the session, for steps the session player shows. */
    offset?: number
}

export interface Journey {
    input: JourneyInput
    maskedRecipient: string
    steps: JourneyStep[]
    outcome: 'converted' | 'dropped'
    landing: string
    device: string
    durationSeconds: number
}

const LINKS = ['Start your trial', 'See what changed', 'Finish setup', 'Read the guide']
const PATHS = [
    ['/pricing', '/signup', '/onboarding', '/project/setup'],
    ['/changelog', '/features/insights', '/docs/getting-started'],
    ['/onboarding', '/settings/team', '/invite'],
    ['/docs/guide', '/docs/install', '/pricing'],
]
const OUTCOMES = ['signed up', 'invited a teammate', 'finished setup', 'started a trial']
const DEVICES = ['Desktop · Chrome', 'Mobile · Safari', 'Desktop · Firefox', 'Desktop · Safari']

function hash(text: string): number {
    let value = 0
    for (const char of text) {
        value = (value * 31 + char.charCodeAt(0)) >>> 0
    }
    return value
}

export function maskEmail(email: string): string {
    const [local, domain] = email.split('@')
    if (!domain) {
        return email ? `${email.slice(0, 1)}•••` : 'Unknown recipient'
    }
    return `${local.slice(0, 1)}•••@${domain}`
}

export function buildJourney(input: JourneyInput): Journey {
    const seed = hash(input.sendId)
    const variant = seed % LINKS.length
    const sent = dayjs(input.sentAt)
    const opened = sent.add(6 + (seed % 50), 'minute')
    const clicked = opened.add(1 + (seed % 4), 'minute')
    const converted = seed % 3 !== 0
    const paths = PATHS[variant]
    const steps: JourneyStep[] = [{ at: sent.toISOString(), kind: 'sent', label: `Sent "${input.messageName}"` }]
    if (input.opened || input.clicked) {
        steps.push({ at: opened.toISOString(), kind: 'opened', label: 'Opened the email' })
    }
    let offset = 0
    if (input.clicked) {
        steps.push({ at: clicked.toISOString(), kind: 'clicked', label: `Clicked "${LINKS[variant]}"`, offset: 0 })
        for (const path of paths) {
            offset += 18 + ((seed >> 3) % 40)
            steps.push({
                at: clicked.add(offset, 'second').toISOString(),
                kind: 'page',
                label: `Viewed ${path}`,
                offset,
            })
        }
        offset += 25
        steps.push({
            at: clicked.add(offset, 'second').toISOString(),
            kind: converted ? 'converted' : 'dropped',
            label: converted ? OUTCOMES[variant] : `Left on ${paths[paths.length - 1]}`,
            offset,
        })
    }
    return {
        input,
        maskedRecipient: maskEmail(input.recipient),
        steps,
        outcome: converted ? 'converted' : 'dropped',
        landing: paths[0],
        device: DEVICES[seed % DEVICES.length],
        durationSeconds: offset + 10,
    }
}

export interface RealRecording {
    id: string
    durationSeconds: number
    startUrl: string | null
}

const recordingCache: Record<string, RealRecording[]> = {}

/** The project's recent recordings. Null while they load, empty when the project has none. */
export function useRealRecordings(): RealRecording[] | null {
    const { currentTeamId } = useValues(teamLogic)
    const key = String(currentTeamId ?? '')
    const [recordings, setRecordings] = useState<RealRecording[] | null>(recordingCache[key] ?? null)
    useEffect(() => {
        if (!currentTeamId || recordingCache[key]) {
            return
        }
        let cancelled = false
        sessionRecordingsList(key, { limit: 20 })
            .then((response) => {
                recordingCache[key] = response.results.map((recording) => ({
                    id: recording.id,
                    durationSeconds: recording.recording_duration,
                    startUrl: recording.start_url ?? null,
                }))
            })
            .catch(() => {
                recordingCache[key] = []
            })
            .finally(() => !cancelled && setRecordings(recordingCache[key]))
        return () => {
            cancelled = true
        }
    }, [currentTeamId, key])
    return recordings
}

/** A real recording to stand in for this journey's session, picked the same way every time. */
export function recordingFor(journey: Journey, recordings: RealRecording[] | null): RealRecording | null {
    if (!recordings || recordings.length === 0 || !journey.input.clicked) {
        return null
    }
    return recordings[hash(journey.input.sendId) % recordings.length]
}
