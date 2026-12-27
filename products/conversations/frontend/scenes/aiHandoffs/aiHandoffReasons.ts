import { AiHandoffReasonEnumApi } from '../../generated/api.schemas'

export const AI_HANDOFF_REASONS: AiHandoffReasonEnumApi[] = [
    AiHandoffReasonEnumApi.ReplyReady,
    AiHandoffReasonEnumApi.QuestionReady,
    AiHandoffReasonEnumApi.NeedsAnswer,
]

export const aiHandoffReasonLabel: Record<AiHandoffReasonEnumApi, string> = {
    [AiHandoffReasonEnumApi.ReplyReady]: 'Reply ready',
    [AiHandoffReasonEnumApi.QuestionReady]: 'Question ready',
    [AiHandoffReasonEnumApi.NeedsAnswer]: 'Needs your answer',
}

export const aiHandoffReasonDescription: Record<AiHandoffReasonEnumApi, string> = {
    [AiHandoffReasonEnumApi.ReplyReady]: 'The AI agent drafted a reply. Review it and send it.',
    [AiHandoffReasonEnumApi.QuestionReady]: 'The AI agent drafted a question for the customer. Review it and send it.',
    [AiHandoffReasonEnumApi.NeedsAnswer]: 'The AI agent could not draft a reply. Its notes are on the ticket.',
}
