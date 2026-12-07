import type {
    HogGoalApi,
    HogGoalEvidenceApi,
    HogGoalFindingApi,
    HogGoalProposalApi,
    HogTaskApi,
    HogTopicStateApi,
} from './generated/api.schemas'
import type { ConversationMessage } from './replica'

export type HogChatEvent =
    | {
          kind: 'finding'
          finding: HogGoalFindingApi
          goal?: HogGoalApi
          proposal?: HogGoalProposalApi
          measured?: HogGoalProposalApi
      }
    | { kind: 'result'; title: string; summary: string; task?: HogTaskApi }
    | { kind: 'report'; title: string; summary: string; details: string; url?: string }

const RESULT = /^“(.+)”\n([\s\S]*)$/
const SHARE = new Intl.NumberFormat('en-US', { style: 'percent', maximumFractionDigits: 2 })

export function chatEvent(state: HogTopicStateApi, message: ConversationMessage): HogChatEvent | null {
    if (!message.background || !message.thread || message.fromUser) {
        return null
    }
    const thread = state.threads.find((row) => row.id === message.thread)
    const report = thread?.report_sources?.external
    if (report && !message.replyThread && thread.messages[0]?.id === message.id) {
        const [summary = '', ...rest] = message.text.trim().split(/\n\s*\n/)
        return {
            kind: 'report',
            title: thread.subject || summary,
            summary,
            details: rest.join('\n\n'),
            url: report.url || undefined,
        }
    }
    const finding = state.goal_findings?.[message.thread]
    if (finding && message.text.startsWith(finding.finding)) {
        const proposals = Object.values(state.goal_proposals ?? {})
        return {
            kind: 'finding',
            finding,
            goal: state.topic.goals.find((goal) => goal.id === finding.goal_id),
            proposal: proposals.find((row) => row.trigger_id === finding.trigger_id),
            measured: proposals.find((row) => row.measure_trigger === finding.trigger_id),
        }
    }
    const result = message.system ? null : RESULT.exec(message.text)
    if (!result) {
        return null
    }
    const [, title, line] = result
    const task = state.tasks.findLast((row) => row.title === title)
    const short = line.trim()
    const clipped = /(\.\.\.|…)$/.test(short)
    const full = task?.result?.trim().split(/\n\s*\n/)[0]
    return {
        kind: 'result',
        title,
        summary: clipped && full?.startsWith(short.replace(/(\.\.\.|…)$/, '')) ? full : short,
        task,
    }
}

export function evidenceChange(row: HogGoalEvidenceApi): { before: string; after: string } {
    const format = (value: number): string => (row.unit === 'ratio' ? SHARE.format(value) : value.toLocaleString())
    return {
        before: format(row.before),
        after: format(row.after),
    }
}
