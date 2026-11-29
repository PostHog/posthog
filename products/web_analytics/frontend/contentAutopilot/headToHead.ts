import type { AEOHeadToHeadApi, AEOHeadToHeadTopicApi } from 'products/web_analytics/frontend/generated/api.schemas'

/** A topic with fewer shared answers than this is hidden, because a share of one or two answers reads as a lead that isn't there. */
export const MIN_TOPIC_SHARED_ANSWERS = 3

export type HeadToHeadLeader = 'own' | 'rival' | 'even'

export interface HeadToHeadTopicRow extends AEOHeadToHeadTopicApi {
    leader: HeadToHeadLeader
}

export interface HeadToHeadTopics {
    /** Your strongest topics first and the competitor's strongest last, then the answers with no topic. */
    rows: HeadToHeadTopicRow[]
    hidden: number
}

export const headToHeadLeader = (ownFirstShare: number): HeadToHeadLeader =>
    ownFirstShare > 0.5 ? 'own' : ownFirstShare < 0.5 ? 'rival' : 'even'

export const headToHeadTopics = (headToHead: AEOHeadToHeadApi): HeadToHeadTopics => {
    const shown = headToHead.topics.filter((topic) => topic.shared_answers >= MIN_TOPIC_SHARED_ANSWERS)
    return {
        rows: shown
            .map((topic) => ({ ...topic, leader: headToHeadLeader(topic.own_first_share) }))
            // Answers with no topic stay last whatever their share, as the backend orders them.
            .sort(
                (a, b) =>
                    Number(a.topic === '') - Number(b.topic === '') ||
                    b.own_first_share - a.own_first_share ||
                    b.shared_answers - a.shared_answers
            ),
        hidden: headToHead.topics.length - shown.length,
    }
}
