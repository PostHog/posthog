import type { AEOHeadToHeadApi, AEOHeadToHeadTopicApi } from 'products/web_analytics/frontend/generated/api.schemas'

/** A topic with fewer shared answers than this is hidden, because an average over one or two answers reads as a lead that isn't there. */
export const MIN_TOPIC_SHARED_ANSWERS = 3

export interface HeadToHeadPlace {
    side: 'own' | 'rival'
    place: number
}

export interface HeadToHeadTopicRow extends AEOHeadToHeadTopicApi {
    /** Both brands, the one named earlier on average first. Your brand goes first when the places are equal. */
    order: [HeadToHeadPlace, HeadToHeadPlace]
}

export interface HeadToHeadTopics {
    /** Your strongest topics first and the competitor's strongest last, then the answers with no topic. */
    rows: HeadToHeadTopicRow[]
    hidden: number
}

const placeOrder = (topic: AEOHeadToHeadTopicApi): [HeadToHeadPlace, HeadToHeadPlace] => {
    const own: HeadToHeadPlace = { side: 'own', place: topic.own_average_place }
    const rival: HeadToHeadPlace = { side: 'rival', place: topic.rival_average_place }
    return rival.place < own.place ? [rival, own] : [own, rival]
}

export const headToHeadTopics = (headToHead: AEOHeadToHeadApi): HeadToHeadTopics => {
    const shown = headToHead.topics.filter((topic) => topic.shared_answers >= MIN_TOPIC_SHARED_ANSWERS)
    return {
        rows: shown
            .map((topic) => ({ ...topic, order: placeOrder(topic) }))
            // Answers with no topic stay last whatever their places, as the backend orders them.
            .sort(
                (a, b) =>
                    Number(a.topic === '') - Number(b.topic === '') ||
                    b.rival_average_place - b.own_average_place - (a.rival_average_place - a.own_average_place) ||
                    b.shared_answers - a.shared_answers
            ),
        hidden: headToHead.topics.length - shown.length,
    }
}
