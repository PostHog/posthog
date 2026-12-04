// PROTOTYPE (throwaway): project-wide rankings derived from the sample messages.
import { GoalEvent, MESSAGES, Message, MessageStats, Timeframe, messageStats } from '../prototypeData'

export interface RankedMessage {
    message: Message
    stats: MessageStats
    lift: number
}

export function topPerformers(messages: Message[], timeframe: Timeframe, goal: GoalEvent, limit = 4): RankedMessage[] {
    return messages
        .map((message) => {
            const stats = messageStats(message, timeframe, goal)
            return { message, stats, lift: stats.convNoClick ? stats.convClicked / stats.convNoClick : 0 }
        })
        .filter((r) => r.stats.sent > 0 && !r.message.anomaly)
        .sort((a, b) => b.lift * Math.sqrt(b.stats.converted + 1) - a.lift * Math.sqrt(a.stats.converted + 1))
        .slice(0, limit)
}

export function anomalies(messages: Message[] = MESSAGES): Message[] {
    return messages.filter((m) => !!m.anomaly)
}
