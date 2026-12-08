import { apiMutator } from '../../../../frontend/src/lib/api-orval-mutator'
/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
import type {
    AIContextAccountPropertyApi,
    AIReplyPlaybookApi,
    AiFeedbackRequestApi,
    AiHumanOutcomeRequestApi,
    AiRerunResponseApi,
    BulkUpdateStatusRequestApi,
    BulkUpdateStatusResponseApi,
    BulkUpdateTagsUUIDRequestApi,
    BulkUpdateTagsUUIDResponseApi,
    ComposeTicketApi,
    ComposeTicketResponseApi,
    ConfigIdApi,
    ConversationsEmailStatusRetrieveParams,
    ConversationsMacrosListParams,
    ConversationsTicketsAiHandoffCountsRetrieveParams,
    ConversationsTicketsAttachmentsCreateBody,
    ConversationsTicketsExternalIssueSearchRetrieveParams,
    ConversationsTicketsListParams,
    ConversationsTicketsMessagesListParams,
    ConversationsTicketsTagsListParams,
    ConversationsViewsListParams,
    EmailChannelOperationResponseApi,
    EmailConfirmForwardingResponseApi,
    EmailConnectApi,
    EmailConnectResponseApi,
    EmailSendTestResponseApi,
    EmailSetDisplayNameApi,
    EmailSetSenderNameTemplateApi,
    EmailSetTrustedRelayApi,
    EmailStatusResponseApi,
    EmailVerifyDomainResponseApi,
    ExternalIssueSearchResponseApi,
    IntercomImportJobApi,
    IntercomImportStartApi,
    PaginatedTicketListApi,
    PaginatedTicketMacroListApi,
    PaginatedTicketMessageListApi,
    PaginatedTicketTagListApi,
    PaginatedTicketViewListApi,
    PatchedTicketExternalReferenceUpdateApi,
    PatchedTicketMacroApi,
    PatchedTicketNoteUpdateRequestApi,
    PatchedTicketUpdateRequestApi,
    PatchedTicketViewApi,
    PylonImportJobApi,
    PylonImportStartApi,
    SetupTestTicketApi,
    SigningSecretApi,
    TicketAiHandoffCountsResponseApi,
    TicketApi,
    TicketAttachmentApi,
    TicketExternalReferenceApi,
    TicketExternalReferenceCreateRequestApi,
    TicketExternalReferenceStatusApi,
    TicketFullEmailApi,
    TicketMacroApi,
    TicketMessageApi,
    TicketNoteCreateRequestApi,
    TicketReplyRequestApi,
    TicketUnreadCountResponseApi,
    TicketUpdateRequestApi,
    TicketViewApi,
    ZendeskImportJobApi,
    ZendeskImportStartApi,
} from './api.schemas'

// https://stackoverflow.com/questions/49579094/typescript-conditional-types-filter-out-readonly-properties-pick-only-requir/49579497#49579497
type IfEquals<X, Y, A = X, B = never> = (<T>() => T extends X ? 1 : 2) extends <T>() => T extends Y ? 1 : 2 ? A : B

type WritableKeys<T> = {
    [P in keyof T]-?: IfEquals<{ [Q in P]: T[P] }, { -readonly [Q in P]: T[P] }, P>
}[keyof T]

type UnionToIntersection<U> = (U extends any ? (k: U) => void : never) extends (k: infer I) => void ? I : never
type DistributeReadOnlyOverUnions<T> = T extends any ? NonReadonly<T> : never

type Writable<T> = Pick<T, WritableKeys<T>>
type NonReadonly<T> = [T] extends [UnionToIntersection<T>]
    ? {
          [P in keyof Writable<T>]: T[P] extends object ? NonReadonly<NonNullable<T[P]>> : T[P]
      }
    : DistributeReadOnlyOverUnions<T>

export const getConversationsAiContextAccountPropertiesListUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/ai_context_account_properties/`
}

/**
 * Account-target Customer analytics properties that can be included in AI reply context. Capped at the first 500 properties by name.
 */
export const conversationsAiContextAccountPropertiesList = async (
    projectId: string,
    options?: RequestInit
): Promise<AIContextAccountPropertyApi[]> => {
    return apiMutator<AIContextAccountPropertyApi[]>(getConversationsAiContextAccountPropertiesListUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getConversationsAiReplyPlaybookRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/ai_reply_playbook/`
}

/**
 * Inherited support-reply playbook for this project, plus the team's custom addendum if any.
 */
export const conversationsAiReplyPlaybookRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<AIReplyPlaybookApi> => {
    return apiMutator<AIReplyPlaybookApi>(getConversationsAiReplyPlaybookRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getConversationsEmailConfirmForwardingCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/email/confirm_forwarding/`
}

/**
 * Return the Gmail forwarding confirmation link for a pending customer communication channel.
 */
export const conversationsEmailConfirmForwardingCreate = async (
    projectId: string,
    configIdApi: ConfigIdApi,
    options?: RequestInit
): Promise<EmailConfirmForwardingResponseApi> => {
    return apiMutator<EmailConfirmForwardingResponseApi>(getConversationsEmailConfirmForwardingCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(configIdApi),
    })
}

export const getConversationsEmailConnectCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/email/connect/`
}

/**
 * Connect a support or customer communication email address to the project.
 */
export const conversationsEmailConnectCreate = async (
    projectId: string,
    emailConnectApi: EmailConnectApi,
    options?: RequestInit
): Promise<EmailConnectResponseApi> => {
    return apiMutator<EmailConnectResponseApi>(getConversationsEmailConnectCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(emailConnectApi),
    })
}

export const getConversationsEmailDisconnectCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/email/disconnect/`
}

/**
 * Disconnect an email channel from the project.
 */
export const conversationsEmailDisconnectCreate = async (
    projectId: string,
    configIdApi: ConfigIdApi,
    options?: RequestInit
): Promise<EmailChannelOperationResponseApi> => {
    return apiMutator<EmailChannelOperationResponseApi>(getConversationsEmailDisconnectCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(configIdApi),
    })
}

export const getConversationsEmailSendTestCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/email/send_test/`
}

/**
 * Send a test email to verify the outbound pipeline works.
 */
export const conversationsEmailSendTestCreate = async (
    projectId: string,
    configIdApi: ConfigIdApi,
    options?: RequestInit
): Promise<EmailSendTestResponseApi> => {
    return apiMutator<EmailSendTestResponseApi>(getConversationsEmailSendTestCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(configIdApi),
    })
}

export const getConversationsEmailSetDefaultCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/email/set_default/`
}

/**
 * Make a support channel the team's default send-from identity.
 */
export const conversationsEmailSetDefaultCreate = async (
    projectId: string,
    configIdApi: ConfigIdApi,
    options?: RequestInit
): Promise<EmailChannelOperationResponseApi> => {
    return apiMutator<EmailChannelOperationResponseApi>(getConversationsEmailSetDefaultCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(configIdApi),
    })
}

export const getConversationsEmailSetDisplayNameCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/email/set_display_name/`
}

/**
 * Change an email channel's sender display name.
 */
export const conversationsEmailSetDisplayNameCreate = async (
    projectId: string,
    emailSetDisplayNameApi: EmailSetDisplayNameApi,
    options?: RequestInit
): Promise<EmailChannelOperationResponseApi> => {
    return apiMutator<EmailChannelOperationResponseApi>(getConversationsEmailSetDisplayNameCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(emailSetDisplayNameApi),
    })
}

export const getConversationsEmailSetSenderNameTemplateCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/email/set_sender_name_template/`
}

/**
 * Set the sender name template used for replies a person writes.
 */
export const conversationsEmailSetSenderNameTemplateCreate = async (
    projectId: string,
    emailSetSenderNameTemplateApi: EmailSetSenderNameTemplateApi,
    options?: RequestInit
): Promise<EmailChannelOperationResponseApi> => {
    return apiMutator<EmailChannelOperationResponseApi>(
        getConversationsEmailSetSenderNameTemplateCreateUrl(projectId),
        {
            ...options,
            method: 'POST',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(emailSetSenderNameTemplateApi),
        }
    )
}

export const getConversationsEmailSetTrustedRelayCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/email/set_trusted_relay/`
}

/**
 * Set the sender trusted to name the customer on relayed support email.
 */
export const conversationsEmailSetTrustedRelayCreate = async (
    projectId: string,
    emailSetTrustedRelayApi: EmailSetTrustedRelayApi,
    options?: RequestInit
): Promise<EmailChannelOperationResponseApi> => {
    return apiMutator<EmailChannelOperationResponseApi>(getConversationsEmailSetTrustedRelayCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(emailSetTrustedRelayApi),
    })
}

export const getConversationsEmailStatusRetrieveUrl = (
    projectId: string,
    params?: ConversationsEmailStatusRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/conversations/email/status/?${stringifiedParams}`
        : `/api/projects/${projectId}/conversations/email/status/`
}

/**
 * Return connected email channels for the project.
 */
export const conversationsEmailStatusRetrieve = async (
    projectId: string,
    params?: ConversationsEmailStatusRetrieveParams,
    options?: RequestInit
): Promise<EmailStatusResponseApi> => {
    return apiMutator<EmailStatusResponseApi>(getConversationsEmailStatusRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getConversationsEmailVerifyDomainCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/email/verify_domain/`
}

/**
 * Trigger Mailgun DNS verification and update local config.
 */
export const conversationsEmailVerifyDomainCreate = async (
    projectId: string,
    configIdApi: ConfigIdApi,
    options?: RequestInit
): Promise<EmailVerifyDomainResponseApi> => {
    return apiMutator<EmailVerifyDomainResponseApi>(getConversationsEmailVerifyDomainCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(configIdApi),
    })
}

export const getConversationsEmailVerifyForwardingCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/email/verify_forwarding/`
}

/**
 * Send a verification email to confirm forwarding for a pending customer communication channel.
 */
export const conversationsEmailVerifyForwardingCreate = async (
    projectId: string,
    configIdApi: ConfigIdApi,
    options?: RequestInit
): Promise<EmailChannelOperationResponseApi> => {
    return apiMutator<EmailChannelOperationResponseApi>(getConversationsEmailVerifyForwardingCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(configIdApi),
    })
}

export const getConversationsIntercomImportsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/intercom_imports/`
}

export const conversationsIntercomImportsCreate = async (
    projectId: string,
    intercomImportStartApi: IntercomImportStartApi,
    options?: RequestInit
): Promise<IntercomImportJobApi> => {
    return apiMutator<IntercomImportJobApi>(getConversationsIntercomImportsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(intercomImportStartApi),
    })
}

export const getConversationsIntercomImportsStatusRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/intercom_imports/status/`
}

export const conversationsIntercomImportsStatusRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<IntercomImportJobApi> => {
    return apiMutator<IntercomImportJobApi>(getConversationsIntercomImportsStatusRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getConversationsMacrosListUrl = (projectId: string, params?: ConversationsMacrosListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/conversations/macros/?${stringifiedParams}`
        : `/api/projects/${projectId}/conversations/macros/`
}

export const conversationsMacrosList = async (
    projectId: string,
    params?: ConversationsMacrosListParams,
    options?: RequestInit
): Promise<PaginatedTicketMacroListApi> => {
    return apiMutator<PaginatedTicketMacroListApi>(getConversationsMacrosListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getConversationsMacrosCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/macros/`
}

export const conversationsMacrosCreate = async (
    projectId: string,
    ticketMacroApi: NonReadonly<TicketMacroApi>,
    options?: RequestInit
): Promise<TicketMacroApi> => {
    return apiMutator<TicketMacroApi>(getConversationsMacrosCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(ticketMacroApi),
    })
}

export const getConversationsMacrosRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/conversations/macros/${id}/`
}

export const conversationsMacrosRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<TicketMacroApi> => {
    return apiMutator<TicketMacroApi>(getConversationsMacrosRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getConversationsMacrosPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/conversations/macros/${id}/`
}

export const conversationsMacrosPartialUpdate = async (
    projectId: string,
    id: string,
    patchedTicketMacroApi?: NonReadonly<PatchedTicketMacroApi>,
    options?: RequestInit
): Promise<TicketMacroApi> => {
    return apiMutator<TicketMacroApi>(getConversationsMacrosPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedTicketMacroApi),
    })
}

export const getConversationsMacrosDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/conversations/macros/${id}/`
}

export const conversationsMacrosDestroy = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getConversationsMacrosDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getConversationsMacrosUsedCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/conversations/macros/${id}/used/`
}

export const conversationsMacrosUsedCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<TicketMacroApi> => {
    return apiMutator<TicketMacroApi>(getConversationsMacrosUsedCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getConversationsPylonImportsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/pylon_imports/`
}

export const conversationsPylonImportsCreate = async (
    projectId: string,
    pylonImportStartApi: PylonImportStartApi,
    options?: RequestInit
): Promise<PylonImportJobApi> => {
    return apiMutator<PylonImportJobApi>(getConversationsPylonImportsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(pylonImportStartApi),
    })
}

export const getConversationsPylonImportsStatusRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/pylon_imports/status/`
}

export const conversationsPylonImportsStatusRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<PylonImportJobApi> => {
    return apiMutator<PylonImportJobApi>(getConversationsPylonImportsStatusRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getConversationsSigningSecretRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/signing_secret/`
}

/**
 * The signing secret used for widget identity verification in this project.
 */
export const conversationsSigningSecretRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<SigningSecretApi> => {
    return apiMutator<SigningSecretApi>(getConversationsSigningSecretRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getConversationsSigningSecretExpirePreviousCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/signing_secret/expire_previous/`
}

/**
 * End the rotation grace window now: the previous secret stops verifying immediately. Use it when the replaced secret may be compromised, or once every server runs the new one.
 */
export const conversationsSigningSecretExpirePreviousCreate = async (
    projectId: string,
    options?: RequestInit
): Promise<SigningSecretApi> => {
    return apiMutator<SigningSecretApi>(getConversationsSigningSecretExpirePreviousCreateUrl(projectId), {
        ...options,
        method: 'POST',
    })
}

export const getConversationsSigningSecretRotateCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/signing_secret/rotate/`
}

/**
 * Generate a new signing secret. The previous secret keeps verifying identity hashes for 48 hours, then expires.
 */
export const conversationsSigningSecretRotateCreate = async (
    projectId: string,
    options?: RequestInit
): Promise<SigningSecretApi> => {
    return apiMutator<SigningSecretApi>(getConversationsSigningSecretRotateCreateUrl(projectId), {
        ...options,
        method: 'POST',
    })
}

export const getConversationsTicketsListUrl = (projectId: string, params?: ConversationsTicketsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/conversations/tickets/?${stringifiedParams}`
        : `/api/projects/${projectId}/conversations/tickets/`
}

/**
 * List tickets with person data attached.
 */
export const conversationsTicketsList = async (
    projectId: string,
    params?: ConversationsTicketsListParams,
    options?: RequestInit
): Promise<PaginatedTicketListApi> => {
    return apiMutator<PaginatedTicketListApi>(getConversationsTicketsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getConversationsTicketsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/conversations/tickets/${id}/`
}

/**
 * Get single ticket and mark as read by team.
 */
export const conversationsTicketsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<TicketApi> => {
    return apiMutator<TicketApi>(getConversationsTicketsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getConversationsTicketsUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/conversations/tickets/${id}/`
}

/**
 * Handle ticket updates including assignee changes.
 */
export const conversationsTicketsUpdate = async (
    projectId: string,
    id: string,
    ticketUpdateRequestApi?: TicketUpdateRequestApi,
    options?: RequestInit
): Promise<TicketApi> => {
    return apiMutator<TicketApi>(getConversationsTicketsUpdateUrl(projectId, id), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(ticketUpdateRequestApi),
    })
}

export const getConversationsTicketsPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/conversations/tickets/${id}/`
}

/**
 * Mixed into TicketViewSet, so every action checks access to the ticket the same way.
 */
export const conversationsTicketsPartialUpdate = async (
    projectId: string,
    id: string,
    patchedTicketUpdateRequestApi?: PatchedTicketUpdateRequestApi,
    options?: RequestInit
): Promise<TicketApi> => {
    return apiMutator<TicketApi>(getConversationsTicketsPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedTicketUpdateRequestApi),
    })
}

export const getConversationsTicketsDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/conversations/tickets/${id}/`
}

/**
 * Soft-delete a ticket. A daily sweeper hard-deletes it after the grace window.
 */
export const conversationsTicketsDestroy = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getConversationsTicketsDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getConversationsTicketsAiFeedbackCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/conversations/tickets/${id}/ai_feedback/`
}

/**
 * Record reviewer feedback on an AI reply, captured to the internal analytics project.
 */
export const conversationsTicketsAiFeedbackCreate = async (
    projectId: string,
    id: string,
    aiFeedbackRequestApi: AiFeedbackRequestApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getConversationsTicketsAiFeedbackCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(aiFeedbackRequestApi),
    })
}

export const getConversationsTicketsAiHumanOutcomeCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/conversations/tickets/${id}/ai_human_outcome/`
}

/**
 * Record that a human used or edited the latest AI draft.
 */
export const conversationsTicketsAiHumanOutcomeCreate = async (
    projectId: string,
    id: string,
    aiHumanOutcomeRequestApi: AiHumanOutcomeRequestApi,
    options?: RequestInit
): Promise<AiHumanOutcomeRequestApi> => {
    return apiMutator<AiHumanOutcomeRequestApi>(getConversationsTicketsAiHumanOutcomeCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(aiHumanOutcomeRequestApi),
    })
}

export const getConversationsTicketsAiRerunCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/conversations/tickets/${id}/ai_rerun/`
}

/**
 * Start a new Support AI run on this ticket. Its output is a private note and is never sent to the customer.
 */
export const conversationsTicketsAiRerunCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<AiRerunResponseApi> => {
    return apiMutator<AiRerunResponseApi>(getConversationsTicketsAiRerunCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getConversationsTicketsAttachmentsCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/conversations/tickets/${id}/attachments/`
}

/**
 * Upload a file to put in a reply to this ticket.
 *
 * Images are validated and shown inline. Other files are stored as they are and
 * served as a download. A document on a widget ticket is private: its URL needs a signed-in
 * team member, and the widget gives the customer a short-lived link.
 */
export const conversationsTicketsAttachmentsCreate = async (
    projectId: string,
    id: string,
    conversationsTicketsAttachmentsCreateBody?: ConversationsTicketsAttachmentsCreateBody,
    options?: RequestInit
): Promise<TicketAttachmentApi> => {
    const formData = new FormData()
    if (conversationsTicketsAttachmentsCreateBody?.file !== undefined) {
        formData.append(`file`, conversationsTicketsAttachmentsCreateBody.file)
    }

    return apiMutator<TicketAttachmentApi>(getConversationsTicketsAttachmentsCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        body: formData,
    })
}

export const getConversationsTicketsAttachmentsRetrieveUrl = (projectId: string, id: string, mediaId: string) => {
    return `/api/projects/${projectId}/conversations/tickets/${id}/attachments/${mediaId}/`
}

/**
 * Download a private document from this ticket.
 *
 * A document is served only while a message on this ticket links it, and only when the
 * author of that message uploaded it.
 */
export const conversationsTicketsAttachmentsRetrieve = async (
    projectId: string,
    id: string,
    mediaId: string,
    options?: RequestInit
): Promise<unknown> => {
    return apiMutator<unknown>(getConversationsTicketsAttachmentsRetrieveUrl(projectId, id, mediaId), {
        ...options,
        method: 'GET',
    })
}

export const getConversationsTicketsExternalReferencesListUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/conversations/tickets/${id}/external_references/`
}

/**
 * List the GitHub, GitLab, Linear and Jira issues linked to a ticket, oldest first.
 */
export const conversationsTicketsExternalReferencesList = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<TicketExternalReferenceApi[]> => {
    return apiMutator<TicketExternalReferenceApi[]>(getConversationsTicketsExternalReferencesListUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getConversationsTicketsExternalReferencesCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/conversations/tickets/${id}/external_references/`
}

/**
 * Create a new issue in a tracker and link it to the ticket, or link one that already exists.
 *
 * An existing GitHub pull request can be linked the same way as an issue.
 *
 * A new issue gets a link back to the ticket. Customer messages are not copied into the issue.
 */
export const conversationsTicketsExternalReferencesCreate = async (
    projectId: string,
    id: string,
    ticketExternalReferenceCreateRequestApi: TicketExternalReferenceCreateRequestApi,
    options?: RequestInit
): Promise<TicketExternalReferenceApi> => {
    return apiMutator<TicketExternalReferenceApi>(getConversationsTicketsExternalReferencesCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(ticketExternalReferenceCreateRequestApi),
    })
}

export const getConversationsTicketsExternalReferencesPartialUpdateUrl = (
    projectId: string,
    id: string,
    referenceId: string
) => {
    return `/api/projects/${projectId}/conversations/tickets/${id}/external_references/${referenceId}/`
}

/**
 * Share a linked pull request with the customer of the ticket, or stop sharing it.
 *
 * The customer sees the pull request's title and current status on their own ticket, never its link.
 * To share a pull request, the caller needs access to the integration it was linked with. To stop
 * sharing needs no such access, because that only takes data away from the customer.
 */
export const conversationsTicketsExternalReferencesPartialUpdate = async (
    projectId: string,
    id: string,
    referenceId: string,
    patchedTicketExternalReferenceUpdateApi?: PatchedTicketExternalReferenceUpdateApi,
    options?: RequestInit
): Promise<TicketExternalReferenceApi> => {
    return apiMutator<TicketExternalReferenceApi>(
        getConversationsTicketsExternalReferencesPartialUpdateUrl(projectId, id, referenceId),
        {
            ...options,
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(patchedTicketExternalReferenceUpdateApi),
        }
    )
}

export const getConversationsTicketsExternalReferencesDestroyUrl = (
    projectId: string,
    id: string,
    referenceId: string
) => {
    return `/api/projects/${projectId}/conversations/tickets/${id}/external_references/${referenceId}/`
}

/**
 * Unlink an issue from the ticket. The issue in the tracker is not changed.
 */
export const conversationsTicketsExternalReferencesDestroy = async (
    projectId: string,
    id: string,
    referenceId: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getConversationsTicketsExternalReferencesDestroyUrl(projectId, id, referenceId), {
        ...options,
        method: 'DELETE',
    })
}

export const getConversationsTicketsExternalReferencesStatusesListUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/conversations/tickets/${id}/external_references/statuses/`
}

/**
 * Read the current status of the issues and pull requests linked to a ticket from their trackers.
 *
 * A linked issue is left out when its integration is disconnected or not available to the caller,
 * when the tracker no longer has the issue, or when the tracker does not answer. Statuses can be
 * up to a minute old.
 */
export const conversationsTicketsExternalReferencesStatusesList = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<TicketExternalReferenceStatusApi[]> => {
    return apiMutator<TicketExternalReferenceStatusApi[]>(
        getConversationsTicketsExternalReferencesStatusesListUrl(projectId, id),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getConversationsTicketsMessagesListUrl = (
    projectId: string,
    id: string,
    params?: ConversationsTicketsMessagesListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/conversations/tickets/${id}/messages/?${stringifiedParams}`
        : `/api/projects/${projectId}/conversations/tickets/${id}/messages/`
}

/**
 * Return the message thread for a ticket, ordered chronologically (paginated).
 */
export const conversationsTicketsMessagesList = async (
    projectId: string,
    id: string,
    params?: ConversationsTicketsMessagesListParams,
    options?: RequestInit
): Promise<PaginatedTicketMessageListApi> => {
    return apiMutator<PaginatedTicketMessageListApi>(getConversationsTicketsMessagesListUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getConversationsTicketsMessagesFullEmailRetrieveUrl = (
    projectId: string,
    id: string,
    messageId: string
) => {
    return `/api/projects/${projectId}/conversations/tickets/${id}/messages/${messageId}/full_email/`
}

/**
 * Return the full inbound email body in Markdown.
 */
export const conversationsTicketsMessagesFullEmailRetrieve = async (
    projectId: string,
    id: string,
    messageId: string,
    options?: RequestInit
): Promise<TicketFullEmailApi> => {
    return apiMutator<TicketFullEmailApi>(
        getConversationsTicketsMessagesFullEmailRetrieveUrl(projectId, id, messageId),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getConversationsTicketsNotesCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/conversations/tickets/${id}/notes/`
}

/**
 * Add a private note to a ticket.
 *
 * The note is visible to your team only. The request has no privacy field, so this
 * endpoint never sends anything to the customer.
 */
export const conversationsTicketsNotesCreate = async (
    projectId: string,
    id: string,
    ticketNoteCreateRequestApi: TicketNoteCreateRequestApi,
    options?: RequestInit
): Promise<TicketMessageApi> => {
    return apiMutator<TicketMessageApi>(getConversationsTicketsNotesCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(ticketNoteCreateRequestApi),
    })
}

export const getConversationsTicketsNotesPartialUpdateUrl = (projectId: string, id: string, messageId: string) => {
    return `/api/projects/${projectId}/conversations/tickets/${id}/notes/${messageId}/`
}

/**
 * Update a private note on a ticket.
 *
 * Only the note's author can edit it. Customer-facing replies cannot be
 * edited (outbound delivery only runs on create).
 */
export const conversationsTicketsNotesPartialUpdate = async (
    projectId: string,
    id: string,
    messageId: string,
    patchedTicketNoteUpdateRequestApi?: PatchedTicketNoteUpdateRequestApi,
    options?: RequestInit
): Promise<TicketMessageApi> => {
    return apiMutator<TicketMessageApi>(getConversationsTicketsNotesPartialUpdateUrl(projectId, id, messageId), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedTicketNoteUpdateRequestApi),
    })
}

export const getConversationsTicketsNotesDestroyUrl = (projectId: string, id: string, messageId: string) => {
    return `/api/projects/${projectId}/conversations/tickets/${id}/notes/${messageId}/`
}

/**
 * Soft-delete a private note on a ticket.
 *
 * Only the note's author can delete it. Customer-facing replies cannot be
 * deleted via this endpoint.
 */
export const conversationsTicketsNotesDestroy = async (
    projectId: string,
    id: string,
    messageId: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getConversationsTicketsNotesDestroyUrl(projectId, id, messageId), {
        ...options,
        method: 'DELETE',
    })
}

export const getConversationsTicketsReplyCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/conversations/tickets/${id}/reply/`
}

/**
 * Post a reply or internal note to a ticket.
 *
 * With is_private=false, the reply is delivered to the customer via the
 * ticket's channel (email, Slack, Teams, GitHub). With is_private=true,
 * the message is stored as an internal note only visible to team members.
 *
 * Retrying an identical message from the same author within a short window returns the
 * original message with a 200 rather than posting it twice, and a 409 while a concurrent
 * request is still creating it.
 */
export const conversationsTicketsReplyCreate = async (
    projectId: string,
    id: string,
    ticketReplyRequestApi: TicketReplyRequestApi,
    options?: RequestInit
): Promise<TicketMessageApi> => {
    return apiMutator<TicketMessageApi>(getConversationsTicketsReplyCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(ticketReplyRequestApi),
    })
}

export const getConversationsTicketsAiHandoffCountsRetrieveUrl = (
    projectId: string,
    params?: ConversationsTicketsAiHandoffCountsRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/conversations/tickets/ai_handoff_counts/?${stringifiedParams}`
        : `/api/projects/${projectId}/conversations/tickets/ai_handoff_counts/`
}

/**
 * Count the tickets the AI agent has handed to a teammate, by what each one needs.
 *
 * Counts only tickets the caller can see. The filter params narrow every count, so the
 * counts match a list request that passes the same params. Returns zeros when support is
 * turned off.
 * @summary Count AI handoffs
 */
export const conversationsTicketsAiHandoffCountsRetrieve = async (
    projectId: string,
    params?: ConversationsTicketsAiHandoffCountsRetrieveParams,
    options?: RequestInit
): Promise<TicketAiHandoffCountsResponseApi> => {
    return apiMutator<TicketAiHandoffCountsResponseApi>(
        getConversationsTicketsAiHandoffCountsRetrieveUrl(projectId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getConversationsTicketsBulkUpdateStatusCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/tickets/bulk_update_status/`
}

/**
 * Update the status of multiple tickets in a single request.
 *
 * Only tickets belonging to the current team are affected; other-team UUIDs
 * are silently ignored. Tickets the caller lacks editor-level access to (denied
 * or view-only via object-level access control) are silently skipped too, the
 * same way single-ticket updates enforce object-level access via get_object().
 * Tickets already in the requested status are skipped.
 */
export const conversationsTicketsBulkUpdateStatusCreate = async (
    projectId: string,
    bulkUpdateStatusRequestApi: BulkUpdateStatusRequestApi,
    options?: RequestInit
): Promise<BulkUpdateStatusResponseApi> => {
    return apiMutator<BulkUpdateStatusResponseApi>(getConversationsTicketsBulkUpdateStatusCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(bulkUpdateStatusRequestApi),
    })
}

export const getConversationsTicketsBulkUpdateTagsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/tickets/bulk_update_tags/`
}

/**
 * Bulk update tags on multiple objects.
 *
 * PAT access: this action has no ``required_scopes=`` on the decorator —
 * inheriting viewsets must add ``"bulk_update_tags"`` to their
 * ``scope_object_write_actions`` list to accept personal API keys.
 * Without that opt-in, ``APIScopePermission`` rejects PAT requests with
 * "This action does not support personal API key access". Done per-viewset
 * so granting ``<scope>:write`` for one resource doesn't leak access to
 * sibling resources that share this mixin.
 *
 * Accepts:
 * - {"ids": [...], "action": "add"|"remove"|"set", "tags": ["tag1", "tag2"]}
 *
 * Actions:
 * - "add": Add tags to existing tags on each object
 * - "remove": Remove specific tags from each object
 * - "set": Replace all tags on each object with the provided list
 */
export const conversationsTicketsBulkUpdateTagsCreate = async (
    projectId: string,
    bulkUpdateTagsUUIDRequestApi: BulkUpdateTagsUUIDRequestApi,
    options?: RequestInit
): Promise<BulkUpdateTagsUUIDResponseApi> => {
    return apiMutator<BulkUpdateTagsUUIDResponseApi>(getConversationsTicketsBulkUpdateTagsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(bulkUpdateTagsUUIDRequestApi),
    })
}

export const getConversationsTicketsComposeCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/tickets/compose/`
}

/**
 * Create a new outbound ticket and send the first message to the customer.
 *
 * Idempotent within a short window: an identical compose retried while the first is still
 * in flight returns 409, and one retried after it committed returns the same ticket with a
 * 200. Only a genuinely new request creates a ticket and emails the customer.
 */
export const conversationsTicketsComposeCreate = async (
    projectId: string,
    composeTicketApi: ComposeTicketApi,
    options?: RequestInit
): Promise<ComposeTicketResponseApi> => {
    return apiMutator<ComposeTicketResponseApi>(getConversationsTicketsComposeCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(composeTicketApi),
    })
}

export const getConversationsTicketsExternalIssueSearchRetrieveUrl = (
    projectId: string,
    params: ConversationsTicketsExternalIssueSearchRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/conversations/tickets/external_issue_search/?${stringifiedParams}`
        : `/api/projects/${projectId}/conversations/tickets/external_issue_search/`
}

/**
 * Search a GitHub, GitLab, Linear or Jira integration for issues to link to a ticket.
 *
 * A GitHub search also returns pull requests.
 */
export const conversationsTicketsExternalIssueSearchRetrieve = async (
    projectId: string,
    params: ConversationsTicketsExternalIssueSearchRetrieveParams,
    options?: RequestInit
): Promise<ExternalIssueSearchResponseApi> => {
    return apiMutator<ExternalIssueSearchResponseApi>(
        getConversationsTicketsExternalIssueSearchRetrieveUrl(projectId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getConversationsTicketsSendTestCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/tickets/send_test/`
}

/**
 * Create a test ticket from the requesting team member, so a new team can see a ticket before a customer writes in.
 *
 * The ticket arrives on the widget channel with the tag "test". A reply to it is stored and is not delivered anywhere.
 */
export const conversationsTicketsSendTestCreate = async (
    projectId: string,
    setupTestTicketApi?: SetupTestTicketApi,
    options?: RequestInit
): Promise<ComposeTicketResponseApi> => {
    return apiMutator<ComposeTicketResponseApi>(getConversationsTicketsSendTestCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(setupTestTicketApi),
    })
}

export const getConversationsTicketsTagsListUrl = (projectId: string, params?: ConversationsTicketsTagsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/conversations/tickets/tags/?${stringifiedParams}`
        : `/api/projects/${projectId}/conversations/tickets/tags/`
}

/**
 * List the names of the tags on the team's tickets, in alphabetical order.
 *
 * A tag counts when at least one ticket the caller can see carries it. Tags used only on
 * other resources, such as insights or dashboards, are left out.
 * @summary List ticket tags
 */
export const conversationsTicketsTagsList = async (
    projectId: string,
    params?: ConversationsTicketsTagsListParams,
    options?: RequestInit
): Promise<PaginatedTicketTagListApi> => {
    return apiMutator<PaginatedTicketTagListApi>(getConversationsTicketsTagsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getConversationsTicketsUnreadCountRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/tickets/unread_count/`
}

/**
 * Get total unread ticket count for the team.
 *
 * Returns the sum of unread_team_count for all non-resolved tickets visible to the
 * caller. The team-wide Redis cache (30s TTL, invalidated on changes) is only used for
 * callers without object-level ticket restrictions, since it holds one unscoped total
 * per team - serving it to a restricted member would leak counts for tickets they can't
 * see.
 * @summary Count unread tickets
 */
export const conversationsTicketsUnreadCountRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<TicketUnreadCountResponseApi> => {
    return apiMutator<TicketUnreadCountResponseApi>(getConversationsTicketsUnreadCountRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getConversationsViewsListUrl = (projectId: string, params?: ConversationsViewsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/conversations/views/?${stringifiedParams}`
        : `/api/projects/${projectId}/conversations/views/`
}

export const conversationsViewsList = async (
    projectId: string,
    params?: ConversationsViewsListParams,
    options?: RequestInit
): Promise<PaginatedTicketViewListApi> => {
    return apiMutator<PaginatedTicketViewListApi>(getConversationsViewsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getConversationsViewsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/views/`
}

export const conversationsViewsCreate = async (
    projectId: string,
    ticketViewApi: NonReadonly<TicketViewApi>,
    options?: RequestInit
): Promise<TicketViewApi> => {
    return apiMutator<TicketViewApi>(getConversationsViewsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(ticketViewApi),
    })
}

export const getConversationsViewsRetrieveUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/conversations/views/${shortId}/`
}

export const conversationsViewsRetrieve = async (
    projectId: string,
    shortId: string,
    options?: RequestInit
): Promise<TicketViewApi> => {
    return apiMutator<TicketViewApi>(getConversationsViewsRetrieveUrl(projectId, shortId), {
        ...options,
        method: 'GET',
    })
}

export const getConversationsViewsPartialUpdateUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/conversations/views/${shortId}/`
}

export const conversationsViewsPartialUpdate = async (
    projectId: string,
    shortId: string,
    patchedTicketViewApi?: NonReadonly<PatchedTicketViewApi>,
    options?: RequestInit
): Promise<TicketViewApi> => {
    return apiMutator<TicketViewApi>(getConversationsViewsPartialUpdateUrl(projectId, shortId), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedTicketViewApi),
    })
}

export const getConversationsViewsDestroyUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/conversations/views/${shortId}/`
}

export const conversationsViewsDestroy = async (
    projectId: string,
    shortId: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getConversationsViewsDestroyUrl(projectId, shortId), {
        ...options,
        method: 'DELETE',
    })
}

export const getConversationsZendeskImportsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/zendesk_imports/`
}

export const conversationsZendeskImportsCreate = async (
    projectId: string,
    zendeskImportStartApi: ZendeskImportStartApi,
    options?: RequestInit
): Promise<ZendeskImportJobApi> => {
    return apiMutator<ZendeskImportJobApi>(getConversationsZendeskImportsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(zendeskImportStartApi),
    })
}

export const getConversationsZendeskImportsStatusRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/conversations/zendesk_imports/status/`
}

export const conversationsZendeskImportsStatusRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<ZendeskImportJobApi> => {
    return apiMutator<ZendeskImportJobApi>(getConversationsZendeskImportsStatusRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}
