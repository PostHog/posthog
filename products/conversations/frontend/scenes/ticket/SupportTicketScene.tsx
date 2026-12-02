import { useActions, useValues } from 'kea'
import { combineUrl, router } from 'kea-router'
import { type CSSProperties, useMemo, useRef } from 'react'

import { LemonButton, LemonModal, Link, Spinner } from '@posthog/lemon-ui'

import { QuillResizer } from 'lib/components/QuillResizer/QuillResizer'
import { FEATURE_FLAGS } from 'lib/constants'
import { Resizer } from 'lib/lemon-ui/Resizer/Resizer'
import { ResizerLogicProps, resizerLogic } from 'lib/lemon-ui/Resizer/resizerLogic'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { getAccessControlDisabledReason, accessLevelSatisfied } from 'lib/utils/accessControlUtils'
import { cn } from 'lib/utils/css-classes'
import { getCurrentTeamId } from 'lib/utils/getAppContext'
import { SceneExport } from 'scenes/sceneTypes'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { useTodayPeopleTitle } from '~/layout/today/todayPeopleRows'
import { TodayScenePinButton } from '~/layout/today/TodayScenePinButton'
import { ProductKey } from '~/queries/schema/schema-general'
import { AccessControlLevel, AccessControlResourceType, Breadcrumb } from '~/types'

import { conversationsTicketsAttachmentsCreate } from 'products/conversations/frontend/generated/api'

import { ChatView } from '../../components/Chat/ChatView'
import type { SimplifiedRepliesProps } from '../../components/ComposerHeader/ComposerHeader'
import { SupportMarkdown } from '../../components/Editor'
import { IdentityBadge } from '../../components/IdentityBadge/IdentityBadge'
import { MacroPicker } from '../../components/Macros/MacroPicker'
import { type Ticket, type TicketStatus, statusOptionsWithoutAll } from '../../types'
import { supportTicketSceneLogic } from './supportTicketSceneLogic'
import { SupportTicketSceneMenuBar } from './SupportTicketSceneMenuBar'
import { useDiscussionTimelineExtras } from './ThreadDiscussions'
import { reportTimelineExtras } from './ThreadReports'
import { TicketSidebar } from './TicketSidebar'

// The list's filters / saved view ride along in the ticket page's query string
// (the ticket row carries them through on navigation). Rebuild the list URL from
// them so the back arrow returns to the view the user came from rather than the
// unfiltered ticket list.

/** The scene's column classes. Quill runs the thread edge to edge, under the menu bar, with no card around it. */
interface TicketLayout {
    scene?: string
    columns?: string
    thread: string
    sidebar: string
}
const LEMON_LAYOUT: TicketLayout = {
    scene: 'pb-4',
    thread: '@min-[48rem]/main-content:pr-2',
    sidebar: '@min-[48rem]/main-content:pl-2',
}
const QUILL_LAYOUT: TicketLayout = {
    // Cancels the scene's side padding and the gap under the menu bar.
    columns: '-mx-4 -mt-4 gap-y-0',
    thread: 'border-b border-border @min-[48rem]/main-content:border-b-0',
    sidebar: 'p-4',
}

const SIDEBAR_DEFAULT_WIDTH = 380
const SIDEBAR_MIN_WIDTH = 300

function sidebarWidth(desiredSize: number | null): number {
    return Math.max(desiredSize ?? SIDEBAR_DEFAULT_WIDTH, SIDEBAR_MIN_WIDTH)
}

export function ticketListBackTo(searchParams: Record<string, any>, name: string = 'Ticket list'): Breadcrumb {
    return {
        name,
        path: combineUrl(urls.supportTickets(), searchParams).url,
        key: 'supportTickets',
    }
}

export const scene: SceneExport<{ ticketId: string; id: string }> = {
    component: SupportTicketScene,
    logic: supportTicketSceneLogic,
    productKey: ProductKey.CONVERSATIONS,
    // `id` must match supportTicketSceneLogic's `key((props) => props.id)` so the logic instance
    // App.tsx binds via BindLogic (and that the side panel context reads) is the same keyed
    // instance the component builds directly — otherwise the side panel reads a never-populated
    // logic instance and the access control tab never appears.
    paramsToProps: ({ params: { ticketId } }) => ({ ticketId: ticketId || 'new', id: ticketId || 'new' }),
}

// The rendered label is "<Send|Attach> and set <statusLabel>", depending on the private note checkbox
const SEND_AND_SET_STATUS_OPTIONS: { value: TicketStatus; statusLabel: string }[] = [
    { value: 'pending', statusLabel: 'pending' },
    { value: 'on_hold', statusLabel: 'on hold' },
    { value: 'resolved', statusLabel: 'resolved' },
]

export function simplifiedRepliesFor(ticket: Ticket, emailRecipients: string): SimplifiedRepliesProps {
    const customer =
        ticket.person?.properties?.name ||
        ticket.person?.properties?.email ||
        ticket.anonymous_traits?.name ||
        ticket.anonymous_traits?.email ||
        null
    // Person properties and traits can hold any JSON value, and React cannot render an object.
    const customerText = customer === null || typeof customer === 'string' ? customer : JSON.stringify(customer)
    return {
        recipient: ticket.channel_source === 'email' ? emailRecipients : customerText,
        statusLabel: statusOptionsWithoutAll.find((option) => option.value === ticket.status)?.label,
    }
}

export function SupportTicketScene({ ticketId }: { ticketId: string }): JSX.Element {
    const logic = supportTicketSceneLogic({ id: ticketId || 'new' })
    const {
        ticket,
        ticketLoading,
        chatMessages,
        deliveryStatusByMessageId,
        messagesLoading,
        messageSending,
        hasMoreMessages,
        olderMessagesLoading,
        linkedReports,
        chatPanelWidth,
        unsavedTicketChanges,
        draftContent,
        draftIsPrivate,
        draftModeEnabled,
        replyRecipientDescription,
        emailReplyBlockedReason,
        latestAiMessage,
        latestAiDraftId,
        feedbackByMessageId,
        editingMessageId,
        discussionsEnabled,
        fullEmailContent,
        fullEmailContentLoading,
        fullEmailMessageId,
        composerPrefillAt,
        composerInsertAt,
        pendingComposerInsert,
        aiDraftApplying,
    } = useValues(logic)
    // The list's filters / saved view ride along in this page's query string
    // (the ticket row carries them through on navigation). Preserve them on the
    // back arrow so it returns to the view the user came from rather than the
    // unfiltered ticket list (see ticketListBackTo).
    const { searchParams } = useValues(router)
    const {
        sendMessage,
        loadOlderMessages,
        setDraftContent,
        setDraftIsPrivate,
        setDraftModeEnabled,
        submitAiReplyFeedback,
        startEditingMessage,
        cancelEditingMessage,
        deleteMessage,
        loadFullEmail,
        closeFullEmail,
        applyAiDraft,
        insertMacro,
    } = useActions(logic)

    const { user } = useValues(userLogic)
    const { featureFlags } = useValues(featureFlagLogic)
    const ticketsTitle = useTodayPeopleTitle('support')
    const simplifiedReplies = !!featureFlags[FEATURE_FLAGS.PRODUCT_SUPPORT_SIMPLIFIED_REPLIES]
    const todayRailNav = !!featureFlags[FEATURE_FLAGS.TODAY_RAIL_NAV]
    const layout = todayRailNav ? QUILL_LAYOUT : LEMON_LAYOUT
    // Widget tickets stay images only until the widget can render file links.
    const canAttachFiles = !!ticket && ticket.channel_source !== 'widget'
    const { currentTeam } = useValues(teamLogic)
    const aiSuggestionsEnabled = !!currentTeam?.conversations_settings?.ai_suggestions_enabled

    const conversationsSettingsUrl = urls.settings('environment-conversations', 'conversations-channels')
    const replyDisabledReason: JSX.Element | undefined = emailReplyBlockedReason
        ? {
              email_disabled: (
                  <>
                      Replies can't be emailed because this project has no connected email channel.{' '}
                      <Link to={conversationsSettingsUrl}>Connect an email address</Link> to reply to this customer.
                  </>
              ),
              no_recipient: (
                  <>
                      This ticket has no customer email address, so a reply can't be delivered. You can still attach a
                      private note.
                  </>
              ),
              no_channel: (
                  <>
                      This ticket isn't linked to any of your email channels, so replies can't be sent.{' '}
                      <Link to={conversationsSettingsUrl}>Manage email channels</Link>
                  </>
              ),
          }[emailReplyBlockedReason]
        : undefined

    const canEditTicket = accessLevelSatisfied(
        AccessControlResourceType.Ticket,
        ticket?.user_access_level ?? AccessControlLevel.None,
        AccessControlLevel.Editor
    )

    const sendDisabledReason =
        getAccessControlDisabledReason(
            AccessControlResourceType.Ticket,
            AccessControlLevel.Editor,
            ticket?.user_access_level
        ) ?? undefined

    const chatPanelRef = useRef<HTMLDivElement>(null)

    const resizerLogicProps: ResizerLogicProps = {
        containerRef: chatPanelRef,
        logicKey: 'support-ticket-resizer',
        persistent: true,
        placement: 'right',
    }

    const { desiredSize } = useValues(resizerLogic(resizerLogicProps))

    // Quill sizes the sidebar and gives the conversation the rest: most agents widen the conversation.
    const sidebarRef = useRef<HTMLDivElement>(null)
    const sidebarResizerProps: ResizerLogicProps = {
        containerRef: sidebarRef,
        logicKey: 'support-ticket-sidebar-resizer',
        persistent: true,
        placement: 'left',
    }
    const { desiredSize: desiredSidebarSize } = useValues(resizerLogic(sidebarResizerProps))

    // Above the early returns below: this scene renders a spinner and a not-found state before the
    // thread, and a hook can't be called on only some of those paths.
    const discussionExtras = useDiscussionTimelineExtras(ticket?.id, discussionsEnabled)
    const threadExtras = useMemo(
        () => [...reportTimelineExtras(linkedReports), ...discussionExtras],
        [discussionExtras, linkedReports]
    )

    if (ticketLoading) {
        return (
            <SceneContent>
                <div className="flex items-center justify-center h-96">
                    <Spinner className="text-4xl" />
                </div>
            </SceneContent>
        )
    }

    const isNewTicket = ticketId === 'new'

    if (!ticket && !isNewTicket) {
        return (
            <SceneContent>
                <div className="flex items-center justify-center h-96">
                    <div className="text-center">
                        <h2 className="text-xl font-semibold mb-2">Ticket not found</h2>
                        <LemonButton type="primary" to={urls.supportTickets()}>
                            Back to tickets
                        </LemonButton>
                    </div>
                </div>
            </SceneContent>
        )
    }

    return (
        <SceneContent className={cn('flex-1 min-h-0', layout.scene)}>
            <SupportTicketSceneMenuBar ticketId={ticketId} />
            <SceneTitleSection
                nameAction={<TodayScenePinButton />}
                name={`Ticket: ${ticket?.ticket_number?.toString() || ticket?.id || ''}`}
                nameSuffix={
                    ticket && ticket.identity_verified !== true ? (
                        <IdentityBadge verified={ticket.identity_verified} />
                    ) : undefined
                }
                description=""
                resourceType={ticketsTitle?.resourceType ?? { type: 'conversation' }}
                forceBackTo={ticketListBackTo(searchParams, ticketsTitle?.name ?? undefined)}
            />
            <LemonModal title="Full email" isOpen={fullEmailMessageId !== null} onClose={closeFullEmail}>
                {fullEmailContentLoading ? (
                    <div className="flex h-40 items-center justify-center">
                        <Spinner />
                    </div>
                ) : (
                    <div className="max-h-96 overflow-y-auto break-words text-sm">
                        <SupportMarkdown disableImages>{fullEmailContent ?? ''}</SupportMarkdown>
                    </div>
                )}
            </LemonModal>

            {/* Overflow clipping is only safe side-by-side, where the thread has a bounded height.
                Stacked, the thread is content-sized; clipping here would collapse it. */}
            <div
                className={cn(
                    'flex flex-col gap-y-4 @min-[48rem]/main-content:flex-row @min-[48rem]/main-content:flex-1 @min-[48rem]/main-content:min-h-0 @min-[48rem]/main-content:overflow-hidden',
                    layout.columns
                )}
            >
                <div
                    style={todayRailNav ? undefined : { width: chatPanelWidth(desiredSize) }}
                    className={cn(
                        'relative min-h-80 @min-[48rem]/main-content:h-full @min-[48rem]/main-content:min-h-0 @min-[48rem]/main-content:flex @min-[48rem]/main-content:flex-col',
                        todayRailNav
                            ? 'min-w-0 flex-1'
                            : 'shrink-0 max-w-full @min-[48rem]/main-content:max-w-[calc(100%-300px)]',
                        layout.thread
                    )}
                    ref={chatPanelRef}
                >
                    {/* Main conversation area */}
                    <ChatView
                        fillParent
                        collapseUntilActive
                        threadId={ticketId}
                        threadExtras={threadExtras}
                        messages={chatMessages}
                        messagesLoading={messagesLoading}
                        messageSending={messageSending}
                        hasMoreMessages={hasMoreMessages}
                        olderMessagesLoading={olderMessagesLoading}
                        onSendMessage={sendMessage}
                        onLoadOlderMessages={loadOlderMessages}
                        channel={ticket?.channel_source}
                        showPrivateOption
                        deliveryStatusByMessageId={deliveryStatusByMessageId}
                        draftContent={draftContent}
                        onDraftChange={setDraftContent}
                        isPrivate={draftIsPrivate}
                        onPrivateChange={setDraftIsPrivate}
                        draftMode={draftModeEnabled}
                        onDraftModeChange={setDraftModeEnabled}
                        sendConfirmationMessage={`This will send to ${replyRecipientDescription}`}
                        sendAndSetStatusOptions={ticket ? SEND_AND_SET_STATUS_OPTIONS : undefined}
                        simplifiedReplies={
                            simplifiedReplies && ticket
                                ? simplifiedRepliesFor(ticket, replyRecipientDescription)
                                : undefined
                        }
                        unsavedTicketChanges={unsavedTicketChanges}
                        replyDisabledReason={replyDisabledReason}
                        sendDisabledReason={sendDisabledReason}
                        latestAiMessageId={latestAiMessage?.id ?? null}
                        latestAiDraftId={latestAiDraftId}
                        feedbackByMessageId={feedbackByMessageId}
                        showAiReplyFeedback={aiSuggestionsEnabled}
                        aiReplyFeedbackDisabledReason={sendDisabledReason}
                        onSubmitAiReplyFeedback={submitAiReplyFeedback}
                        currentUserId={user?.id ?? null}
                        canEditTicket={canEditTicket}
                        editingMessageId={editingMessageId}
                        onEditMessage={startEditingMessage}
                        onDeleteMessage={deleteMessage}
                        onCancelEdit={cancelEditingMessage}
                        fullEmailLoadingMessageId={fullEmailContentLoading ? fullEmailMessageId : null}
                        onViewFullEmail={loadFullEmail}
                        composerPrefillAt={composerPrefillAt}
                        composerInsertAt={composerInsertAt}
                        composerInsertContent={pendingComposerInsert}
                        enableMacros
                        onAttachFile={
                            canAttachFiles
                                ? (file) =>
                                      conversationsTicketsAttachmentsCreate(String(getCurrentTeamId()), ticketId, {
                                          file,
                                      })
                                : undefined
                        }
                        onInsertMacro={(macro) => insertMacro(macro, 'slash')}
                        macroPicker={
                            <MacroPicker
                                disabledReason={sendDisabledReason}
                                onInsert={(macro) => insertMacro(macro, 'button')}
                            />
                        }
                        aiSources={ticket?.ai_triage?.sources}
                        aiDraftApplying={aiDraftApplying}
                        onApplyAiDraft={applyAiDraft}
                    />
                    {todayRailNav ? null : (
                        <div className="hidden @min-[48rem]/main-content:block">
                            <Resizer {...resizerLogicProps} className="z-20" />
                        </div>
                    )}
                </div>

                {todayRailNav ? (
                    <div
                        ref={sidebarRef}
                        // eslint-disable-next-line react/forbid-dom-props
                        style={{ '--ticket-sidebar-width': `${sidebarWidth(desiredSidebarSize)}px` } as CSSProperties}
                        className="relative w-full shrink-0 @min-[48rem]/main-content:h-full @min-[48rem]/main-content:min-h-0 @min-[48rem]/main-content:w-(--ticket-sidebar-width) @min-[48rem]/main-content:max-w-[50%]"
                    >
                        <QuillResizer
                            resizerProps={sidebarResizerProps}
                            aria-label="Resize ticket details"
                            className="absolute inset-y-0 left-0 z-20 hidden @min-[48rem]/main-content:flex"
                            data-attr="ticket-sidebar-resize-handle"
                        />
                        <TicketSidebar
                            ticketId={ticketId || 'new'}
                            sendDisabledReason={sendDisabledReason}
                            className={layout.sidebar}
                        />
                    </div>
                ) : (
                    <TicketSidebar
                        ticketId={ticketId || 'new'}
                        sendDisabledReason={sendDisabledReason}
                        className={layout.sidebar}
                    />
                )}
            </div>
        </SceneContent>
    )
}
