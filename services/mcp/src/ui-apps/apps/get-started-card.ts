import type { App } from '@modelcontextprotocol/ext-apps'
import { ErrorCode } from '@modelcontextprotocol/sdk/types.js'

import type { ShellAccess } from '../../lib/client-detection'

export const GET_STARTED_TOOL_NAME = 'get-started'

export interface GetStartedCardData {
    project_id: number
    project_name: string
    has_events: boolean
    issued_at: string
    shell_access: ShellAccess
    hog_prompt: string
    hog_setup_message?: string
    github_connect_url: string | null
    snippet: string
    conversation_id: string | null
    _posthogUrl: string
    analytics_groups: Record<string, string>
}

export type CardAction = 'run_hog_setup' | 'copy_hog_prompt' | 'connect_github' | 'copy_snippet'

export type CheckStopReason = 'time_limit' | 'unsupported' | 'errors' | 'other_project'

export type CheckStep =
    | { state: 'received' }
    | { state: 'stopped'; reason: CheckStopReason }
    | { state: 'checking'; failures: number }

export type CheckAnswer =
    | { card: Pick<GetStartedCardData, 'project_id' | 'has_events'> | null; isError?: boolean }
    | { error: unknown }

const FIRST_EVENT_CHECK_INTERVAL_MS = 60_000
export const FIRST_EVENT_CHECK_LIMIT_MS = 30 * 60_000
const MAX_FAILED_CHECKS = 3

// The server reports `maybe` for Cowork and also for Claude chats without a shell, so only `yes` asks the agent to run
// a command.
export function cardActions(
    card: Pick<GetStartedCardData, 'shell_access' | 'github_connect_url' | 'hog_setup_message'>,
    { canSendMessages }: { canSendMessages: boolean }
): CardAction[] {
    if (card.shell_access === 'yes') {
        return [canSendMessages && card.hog_setup_message ? 'run_hog_setup' : 'copy_hog_prompt', 'copy_snippet']
    }
    const github: CardAction[] = card.github_connect_url ? ['connect_github'] : []
    if (card.shell_access === 'no') {
        return [...github, 'copy_snippet', 'copy_hog_prompt']
    }
    return ['copy_hog_prompt', ...github, 'copy_snippet']
}

export async function sendToChat(app: Pick<App, 'sendMessage'> | null, text: string): Promise<boolean> {
    const result = await app?.sendMessage({ role: 'user', content: [{ type: 'text', text }] }).catch(() => undefined)
    return result !== undefined && !result.isError
}

// The window runs from when the server built the card, so a card that a reopened chat shows again does not restart it.
export function checksFirstEvent(card: Pick<GetStartedCardData, 'has_events' | 'issued_at'>, now: number): boolean {
    return !card.has_events && now < Date.parse(card.issued_at) + FIRST_EVENT_CHECK_LIMIT_MS
}

export function firstEventCheckCall(conversationId: string | null): {
    name: string
    arguments: Record<string, string>
} {
    return { name: GET_STARTED_TOOL_NAME, arguments: conversationId ? { conversation_id: conversationId } : {} }
}

// A host without a `tools/call` handler for apps answers MethodNotFound. Any other failure, such as a timeout, can
// pass on its own.
function hostCannotCallTools(error: unknown): boolean {
    return typeof error === 'object' && error !== null && 'code' in error && error.code === ErrorCode.MethodNotFound
}

export function checkStep(
    answer: CheckAnswer,
    { failures, projectId }: { failures: number; projectId: number }
): CheckStep {
    if ('error' in answer && hostCannotCallTools(answer.error)) {
        return { state: 'stopped', reason: 'unsupported' }
    }
    if (!('error' in answer) && !answer.isError && typeof answer.card?.has_events === 'boolean') {
        if (answer.card.project_id !== projectId) {
            return { state: 'stopped', reason: 'other_project' }
        }
        return answer.card.has_events ? { state: 'received' } : { state: 'checking', failures: 0 }
    }
    return failures + 1 >= MAX_FAILED_CHECKS
        ? { state: 'stopped', reason: 'errors' }
        : { state: 'checking', failures: failures + 1 }
}

interface FirstEventWatchHost {
    check: () => Promise<CheckAnswer>
    isHidden: () => boolean
    onFirstEvent: (afterWaiting: boolean) => void
    onBackOnProject: () => void
    onStop: (reason: CheckStopReason) => void
}

type WatchState =
    | { state: 'idle' }
    | { state: 'received' }
    | { state: 'stopped'; reason: CheckStopReason }
    | { state: 'checking'; failures: number; deadline: number; nextCheckAt: number; hiddenSince: number | null }

// Checks one call at a time, so a slow answer never overlaps the next check.
// People leave the tab to do the setup, and the card calls the server only while its tab is visible. So hidden time does
// not use up the check window, and a card that used up its window checks once more each time its tab is shown again.
// A host can load the card again each time the user comes back to the chat, and a card that waited a full minute after
// each load might never check. So a card that loads a minute or more after the server built it checks at once.
export class FirstEventWatch {
    private status: WatchState = { state: 'idle' }
    private timer: ReturnType<typeof setTimeout> | undefined
    private calling = false
    private sawNoEvents = false
    private awayFromProject = false
    private disposed = false

    constructor(
        private readonly host: FirstEventWatchHost,
        private readonly projectId: number
    ) {}

    start(issuedAt: number): void {
        const now = Date.now()
        const firstCheckAt = now - issuedAt < FIRST_EVENT_CHECK_INTERVAL_MS ? now + FIRST_EVENT_CHECK_INTERVAL_MS : now
        this.beginChecks(issuedAt + FIRST_EVENT_CHECK_LIMIT_MS, firstCheckAt)
    }

    startAfterWindow(): void {
        this.status = { state: 'stopped', reason: 'time_limit' }
        if (!this.host.isHidden()) {
            void this.check()
        }
    }

    checkAgain(): void {
        const now = Date.now()
        this.beginChecks(now + FIRST_EVENT_CHECK_LIMIT_MS, now)
    }

    visibilityChanged(): void {
        const now = Date.now()
        const status = this.status
        if (this.host.isHidden()) {
            clearTimeout(this.timer)
            // The window can run out before the next check runs. The card stops now, because a stopped card checks once
            // when its tab is shown again, and the waiting check would stop it without a call.
            if (status.state === 'checking' && now >= status.deadline) {
                this.stop('time_limit')
            } else if (status.state === 'checking' && status.hiddenSince === null) {
                status.hiddenSince = now
            }
            return
        }
        if (status.state === 'checking' && status.hiddenSince !== null) {
            status.deadline += now - status.hiddenSince
            status.hiddenSince = null
        }
        if (status.state === 'checking' || (status.state === 'stopped' && status.reason === 'time_limit')) {
            void this.check()
        }
    }

    dispose(): void {
        this.disposed = true
        clearTimeout(this.timer)
    }

    private beginChecks(deadline: number, nextCheckAt: number): void {
        this.status = {
            state: 'checking',
            failures: 0,
            deadline,
            nextCheckAt,
            hiddenSince: this.host.isHidden() ? Date.now() : null,
        }
        this.schedule()
    }

    private schedule(): void {
        clearTimeout(this.timer)
        const status = this.status
        if (status.state !== 'checking' || this.calling || this.host.isHidden()) {
            return
        }
        const wait = status.nextCheckAt - Date.now()
        if (wait > 0) {
            this.timer = setTimeout(() => void this.check(), wait)
        } else {
            void this.check()
        }
    }

    private async check(): Promise<void> {
        if (this.calling) {
            return
        }
        if (this.status.state === 'checking' && Date.now() >= this.status.deadline) {
            this.stop('time_limit')
            return
        }
        this.calling = true
        let answer: CheckAnswer
        try {
            answer = await this.host.check()
        } catch (error) {
            answer = { error }
        }
        this.calling = false
        if (!this.disposed) {
            this.settle(answer)
        }
    }

    private settle(answer: CheckAnswer): void {
        const status = this.status
        const failures = status.state === 'checking' ? status.failures : 0
        const step = checkStep(answer, { failures, projectId: this.projectId })
        if (step.state === 'received') {
            this.status = { state: 'received' }
            this.host.onFirstEvent(this.sawNoEvents)
            return
        }
        if (step.state === 'checking' && step.failures === 0) {
            this.sawNoEvents = true
            if (this.awayFromProject) {
                this.awayFromProject = false
                this.host.onBackOnProject()
            }
        }
        // A check after the card stopped can only turn it green.
        if (status.state !== 'checking') {
            return
        }
        if (step.state === 'stopped') {
            this.stop(step.reason)
            return
        }
        status.failures = step.failures
        status.nextCheckAt = Date.now() + FIRST_EVENT_CHECK_INTERVAL_MS
        this.schedule()
    }

    private stop(reason: CheckStopReason): void {
        clearTimeout(this.timer)
        this.status = { state: 'stopped', reason }
        if (reason === 'other_project') {
            this.awayFromProject = true
        }
        this.host.onStop(reason)
    }
}
