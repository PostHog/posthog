import { expectLogic } from 'kea-test-utils'

import { lemonToast } from '@posthog/lemon-ui'

import { JSONContent, RichContentEditorType } from 'lib/components/RichContentEditor/types'
import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { sidePanelDiscussionLogic } from '~/layout/navigation-3000/sidepanel/panels/discussion/sidePanelDiscussionLogic'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { ActivityScope } from '~/types'

import { SLACK_IMPORT_POLL_LIMIT, commentsLogic } from './commentsLogic'

const DRAFT_CONTENT: JSONContent = {
    type: 'doc',
    content: [{ type: 'paragraph', content: [{ type: 'text', text: 'draft' }] }],
}

const makeComment = (id: string, sourceComment: string | null = null): Record<string, any> => ({
    id,
    content: id,
    rich_content: null,
    version: 0,
    created_at: '2025-10-08T10:00:00.000Z',
    created_by: null,
    source_comment: sourceComment,
    scope: 'Insight',
    item_id: '1',
    item_context: null,
    is_task: false,
    completed_at: null,
    completed_by: null,
})

const createEditor = (content: JSONContent | null = null): RichContentEditorType =>
    ({
        isEmpty: () => content === null,
        getJSON: () => content,
        getMentions: () => [],
        focus: jest.fn(),
        clear: jest.fn(),
    }) as unknown as RichContentEditorType

describe('commentsLogic', () => {
    let logic: ReturnType<typeof commentsLogic.build>
    let lastCreateBody: Record<string, any> | null = null

    beforeEach(() => {
        lastCreateBody = null
        initKeaTests()
        useMocks({
            get: {
                '/api/projects/:team_id/comments': { results: [] },
                '/api/organizations/:organization_id/members/': { results: [] },
            },
            post: {
                '/api/projects/:team_id/comments': async ({ request }) => {
                    lastCreateBody = (await request.json()) as Record<string, any>
                    return [
                        201,
                        {
                            ...lastCreateBody,
                            id: 'new-comment',
                            created_at: '2025-10-10T00:00:00.000Z',
                            created_by: null,
                            version: 0,
                        },
                    ]
                },
            },
        })
        logic = commentsLogic({ scope: ActivityScope.INSIGHT, item_id: '1' })
        logic.mount()
    })

    it('captures the composer draft when entering reply mode and clears the item context', async () => {
        logic.actions.setRichContentEditor(createEditor(DRAFT_CONTENT))
        await expectLogic(logic, () => {
            logic.actions.setItemContext({ type: 'mark', id: 'ctx' })
            logic.actions.setReplyingComment('thread-1')
        }).toMatchValues({
            composerDrafts: { footer: DRAFT_CONTENT },
            currentComposerDraft: null,
            replyingCommentId: 'thread-1',
            itemContext: null,
        })
        expect(logic.values.selectedCommentId).toBe('thread-1')
    })

    it('cancels an in-progress reply when an item context is set', async () => {
        logic.actions.setRichContentEditor(createEditor(null))
        await expectLogic(logic, () => {
            logic.actions.setReplyingComment('thread-1')
            logic.actions.setItemContext({ type: 'mark', id: 'ctx' })
        }).toMatchValues({
            replyingCommentId: null,
            itemContext: expect.objectContaining({ context: { type: 'mark', id: 'ctx' } }),
        })
    })

    it('only focuses a newly registered editor while a reply or item context is active', () => {
        const footerEditor = createEditor(null)
        logic.actions.setRichContentEditor(footerEditor)
        expect(footerEditor.focus).not.toHaveBeenCalled()

        logic.actions.setReplyingComment('thread-1')
        const inlineEditor = createEditor(null)
        logic.actions.setRichContentEditor(inlineEditor)
        expect(inlineEditor.focus).toHaveBeenCalledWith('end')
    })

    it('creates a reply against the thread root and keeps a cleared, focused composer open', async () => {
        const editor = createEditor(DRAFT_CONTENT)
        logic.actions.setRichContentEditor(editor)
        logic.actions.setReplyingComment('thread-1')
        await expectLogic(logic, () => {
            logic.actions.sendComposedContent(false)
        })
            .toDispatchActions(['sendComposedContentSuccess'])
            .toNotHaveDispatchedActions([sidePanelDiscussionLogic.actionTypes.scrollToLastComment])
            // Reply mode persists so the user can send a follow-up reply straight away
            .toMatchValues({ replyingCommentId: 'thread-1', currentComposerDraft: null })
        expect(lastCreateBody?.source_comment).toBe('thread-1')
        expect(editor.clear).toHaveBeenCalled()
        expect(editor.focus).toHaveBeenCalledWith('end')
    })

    it('scrolls to the bottom after sending a top-level comment', async () => {
        logic.actions.setRichContentEditor(createEditor(DRAFT_CONTENT))
        await expectLogic(logic, () => {
            logic.actions.sendComposedContent(false)
        }).toDispatchActions(['sendComposedContentSuccess', sidePanelDiscussionLogic.actionTypes.scrollToLastComment])
        expect(lastCreateBody?.source_comment).toBeUndefined()
    })

    // A background poller uses refreshComments so a reader keeps their place. loadComments always
    // scrolls to the newest comment, which is right on arrival and wrong every 20 seconds after that.
    it('refreshComments loads the thread without scrolling to the newest comment', async () => {
        useMocks({ get: { '/api/projects/:team_id/comments': { results: [makeComment('thread-1')] } } })

        await expectLogic(logic, () => {
            logic.actions.refreshComments()
        })
            .toDispatchActions(['refreshCommentsSuccess'])
            .toNotHaveDispatchedActions([sidePanelDiscussionLogic.actionTypes.scrollToLastComment])

        expect(logic.values.commentsWithReplies.map((thread) => thread.id)).toEqual(['thread-1'])
    })

    it('loadComments still scrolls to the newest comment', async () => {
        useMocks({ get: { '/api/projects/:team_id/comments': { results: [makeComment('thread-1')] } } })

        await expectLogic(logic, () => {
            logic.actions.loadComments()
        }).toDispatchActions(['loadCommentsSuccess', sidePanelDiscussionLogic.actionTypes.scrollToLastComment])
    })

    // Every loader here writes the same `comments` value and the last to resolve wins. A poll started
    // before a send would otherwise land afterwards carrying a snapshot without the new comment, and
    // the sender would watch their own message disappear for a poll interval.
    it('a refresh in flight does not clobber a comment sent while it was running', async () => {
        useMocks({ get: { '/api/projects/:team_id/comments': { results: [makeComment('thread-1')] } } })
        await expectLogic(logic, () => {
            logic.actions.loadComments()
        }).toDispatchActions(['loadCommentsSuccess'])

        // A poll that hangs until we let it answer, with the pre-send snapshot.
        let answerPoll: () => void = () => {}
        const pollReached = new Promise<void>((resolve) => {
            answerPoll = resolve
        })
        useMocks({
            get: {
                '/api/projects/:team_id/comments': async () => {
                    await pollReached
                    return [200, { results: [makeComment('thread-1')] }]
                },
            },
        })
        logic.actions.refreshComments()

        logic.actions.setRichContentEditor(createEditor(DRAFT_CONTENT))
        await expectLogic(logic, () => {
            logic.actions.sendComposedContent(false)
        }).toDispatchActions(['sendComposedContentSuccess'])
        expect(logic.values.comments?.map((comment) => comment.id)).toContain('new-comment')

        answerPoll()
        await expectLogic(logic).toDispatchActions(['refreshCommentsSuccess'])

        expect(logic.values.comments?.map((comment) => comment.id)).toContain('new-comment')
    })

    it('clears reply mode when the reply target stops rendering after a reload', async () => {
        useMocks({ get: { '/api/projects/:team_id/comments': { results: [makeComment('thread-1')] } } })
        await expectLogic(logic, () => {
            logic.actions.loadComments()
        }).toDispatchActions(['loadCommentsSuccess'])

        logic.actions.setRichContentEditor(createEditor(DRAFT_CONTENT))
        logic.actions.setReplyingComment('thread-1')
        expect(logic.values.replyingCommentId).toBe('thread-1')

        useMocks({ get: { '/api/projects/:team_id/comments': { results: [] } } })
        // The subscription dispatches the clear nested inside the reload dispatch, so
        // assert the resulting state rather than action order
        await expectLogic(logic, () => {
            logic.actions.loadComments()
        }).toDispatchActions(['loadCommentsSuccess'])

        expect(logic.values.replyingCommentId).toBeNull()
        expect(logic.values.composerDrafts['thread-1']).toEqual(DRAFT_CONTENT)
    })

    it('keeps a replied-to thread expanded after the reply flow ends', async () => {
        logic.actions.setRichContentEditor(createEditor(DRAFT_CONTENT))
        logic.actions.setReplyingComment('thread-1')
        expect(logic.values.expandedThreadIds.has('thread-1')).toBe(true)

        await expectLogic(logic, () => {
            logic.actions.sendComposedContent(false)
        }).toDispatchActions(['sendComposedContentSuccess'])

        // Pinned open when the reply started, so the sent reply stays visible even once
        // the user leaves reply mode
        logic.actions.setReplyingComment(null)
        expect(logic.values.expandedThreadIds.has('thread-1')).toBe(true)
    })

    it('lets a selected thread collapse but keeps the reply target open', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/comments': {
                    results: [makeComment('thread-1'), makeComment('reply-1', 'thread-1')],
                },
            },
        })
        await expectLogic(logic, () => {
            logic.actions.loadComments()
        }).toDispatchActions(['loadCommentsSuccess'])

        // Selecting (clicking) a root comment must not block collapsing its thread
        logic.actions.setSelectedComment('thread-1')
        logic.actions.setThreadExpanded('thread-1', true)
        logic.actions.setThreadExpanded('thread-1', false)
        expect(logic.values.expandedThreadIds.has('thread-1')).toBe(false)

        // But the thread hosting the inline composer cannot be collapsed out from under it
        logic.actions.setRichContentEditor(createEditor(null))
        logic.actions.setReplyingComment('thread-1')
        logic.actions.setThreadExpanded('thread-1', false)
        expect(logic.values.expandedThreadIds.has('thread-1')).toBe(true)
    })

    it('startNewComment exits reply mode and focuses the footer composer once it registers', () => {
        logic.actions.setRichContentEditor(createEditor(DRAFT_CONTENT))
        logic.actions.setReplyingComment('thread-1')

        logic.actions.startNewComment()
        expect(logic.values.replyingCommentId).toBeNull()
        // Deregistered so callers waiting for the footer editor never grab the outgoing one
        expect(logic.values.richContentEditor).toBeNull()

        const footerEditor = createEditor(null)
        logic.actions.setRichContentEditor(footerEditor)
        expect(footerEditor.focus).toHaveBeenCalledWith('end')

        // One-shot: an unrelated later remount must not steal focus
        const remountedEditor = createEditor(null)
        logic.actions.setRichContentEditor(remountedEditor)
        expect(remountedEditor.focus).not.toHaveBeenCalled()
    })

    it('expands the thread containing a deep-linked comment', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/comments': {
                    results: [makeComment('thread-1'), makeComment('reply-1', 'thread-1')],
                },
            },
        })
        await expectLogic(logic, () => {
            logic.actions.loadComments()
        }).toDispatchActions(['loadCommentsSuccess'])
        expect(logic.values.expandedThreadIds.has('thread-1')).toBe(false)

        // Deep link to a reply reveals its thread
        logic.actions.setSelectedComment('reply-1', true)
        expect(logic.values.expandedThreadIds.has('thread-1')).toBe(true)

        // Deep link to a thread root reveals its replies too
        logic.actions.setThreadExpanded('thread-1', false)
        logic.actions.setSelectedComment('thread-1', true)
        expect(logic.values.expandedThreadIds.has('thread-1')).toBe(true)
    })

    it('does not expand a thread when a comment is selected by clicking', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/comments': {
                    results: [makeComment('thread-1'), makeComment('reply-1', 'thread-1')],
                },
            },
        })
        await expectLogic(logic, () => {
            logic.actions.loadComments()
        }).toDispatchActions(['loadCommentsSuccess'])

        // Clicking inside a comment (e.g. its emoji reaction button) selects it for the
        // highlight wash - that must not expand the collapsed thread
        logic.actions.setSelectedComment('thread-1')

        expect(logic.values.selectedCommentId).toBe('thread-1')
        expect(logic.values.expandedThreadIds.has('thread-1')).toBe(false)
    })

    it('reveals a deep-linked comment that was selected before comments loaded', async () => {
        // Deep link lands while comments are still loading - nothing to reveal yet
        logic.actions.setSelectedComment('reply-1', true)

        useMocks({
            get: {
                '/api/projects/:team_id/comments': {
                    results: [makeComment('thread-1'), makeComment('reply-1', 'thread-1')],
                },
            },
        })
        await expectLogic(logic, () => {
            logic.actions.loadComments()
        })
            .toDispatchActions(['loadCommentsSuccess'])
            .toNotHaveDispatchedActions([sidePanelDiscussionLogic.actionTypes.scrollToLastComment])

        expect(logic.values.expandedThreadIds.has('thread-1')).toBe(true)

        // The pending reveal is one-shot: collapsing and reloading must not re-expand
        logic.actions.setThreadExpanded('thread-1', false)
        await expectLogic(logic, () => {
            logic.actions.loadComments()
        }).toDispatchActions(['loadCommentsSuccess'])
        expect(logic.values.expandedThreadIds.has('thread-1')).toBe(false)
    })

    it('keeps a separate draft per thread', () => {
        const OTHER_DRAFT: JSONContent = {
            type: 'doc',
            content: [{ type: 'paragraph', content: [{ type: 'text', text: 'other' }] }],
        }
        logic.actions.setRichContentEditor(createEditor(DRAFT_CONTENT))
        logic.actions.setReplyingComment('thread-1')

        // Simulate typing in thread-1's inline composer, then switching to thread-2
        logic.actions.setRichContentEditor(createEditor(OTHER_DRAFT))
        logic.actions.setReplyingComment('thread-2')

        // thread-1's text stays in its own slot instead of following into thread-2's composer
        expect(logic.values.composerDrafts['thread-1']).toEqual(OTHER_DRAFT)
        expect(logic.values.currentComposerDraft).toBeNull()

        // Returning to thread-1 restores its own draft
        logic.actions.setReplyingComment('thread-1')
        expect(logic.values.currentComposerDraft).toEqual(OTHER_DRAFT)
    })

    it('syncs isEmpty from the editor when a composer registers', () => {
        logic.actions.setRichContentEditor(createEditor(DRAFT_CONTENT))
        expect(logic.values.isEmpty).toBe(false)

        // A fresh empty composer replaces it (e.g. switching to a thread with no draft)
        logic.actions.setRichContentEditor(createEditor(null))
        expect(logic.values.isEmpty).toBe(true)

        // A composer seeded from a restored draft must enable sending straight away
        logic.actions.setRichContentEditor(createEditor(DRAFT_CONTENT))
        expect(logic.values.isEmpty).toBe(false)
    })

    it('does not clear a composer that replaced the sender mid-flight', async () => {
        const replyEditor = createEditor(DRAFT_CONTENT)
        logic.actions.setRichContentEditor(replyEditor)
        logic.actions.setReplyingComment('thread-1')

        const footerEditor = createEditor(DRAFT_CONTENT)
        await expectLogic(logic, () => {
            logic.actions.sendComposedContent(false)
            // The user bails to a new comment while the POST is in flight
            logic.actions.startNewComment()
            logic.actions.setRichContentEditor(footerEditor)
        })
            .toDispatchActions(['sendComposedContentSuccess'])
            .toNotHaveDispatchedActions([sidePanelDiscussionLogic.actionTypes.scrollToLastComment])

        // The reply that sent is classified from send-time state, and the footer composer is untouched
        expect(footerEditor.clear).not.toHaveBeenCalled()
        expect(logic.values.composerDrafts['thread-1']).toBeNull()
    })

    it('startNewComment without an active reply keeps the mounted footer editor registered', () => {
        const footerEditor = createEditor(null)
        logic.actions.setRichContentEditor(footerEditor)

        logic.actions.startNewComment()

        // No reply to exit means no remount is coming - deregistering here would orphan the composer
        expect(logic.values.richContentEditor).toBe(footerEditor)
        expect(footerEditor.focus).toHaveBeenCalledWith('end')
    })

    // How "Discuss with team" opens the panel: start a fresh comment, then point it at Slack. The
    // order matters - leaving reply mode resets the composer's Slack state, so arming it first would
    // silently drop the toggle and open a plain comment box instead.
    it('keeps the Slack toggle armed after exiting reply mode, and still focuses the composer', () => {
        logic.actions.setRichContentEditor(createEditor(DRAFT_CONTENT))
        logic.actions.setReplyingComment('thread-1')

        logic.actions.startNewComment()
        logic.actions.setComposerSendToSlack(true)
        logic.actions.setComposerSlackIntegrationId(7)

        expect(logic.values.composerSendToSlack).toBe(true)
        expect(logic.values.composerSlackIntegrationId).toBe(7)

        const footerEditor = createEditor(null)
        logic.actions.setRichContentEditor(footerEditor)
        expect(footerEditor.focus).toHaveBeenCalledWith('end')
        expect(logic.values.composerSendToSlack).toBe(true)
    })

    it('a send that bails on empty content leaves stashed drafts untouched', async () => {
        logic.actions.setRichContentEditor(createEditor(DRAFT_CONTENT))
        logic.actions.setReplyingComment('thread-1') // stashes the footer draft
        logic.actions.setRichContentEditor(createEditor(null))

        // The loader early-returns on empty content but still resolves as a success
        await expectLogic(logic, () => {
            logic.actions.sendComposedContent(false)
        })
            .toDispatchActions(['sendComposedContentSuccess'])
            .toNotHaveDispatchedActions([sidePanelDiscussionLogic.actionTypes.scrollToLastComment])

        expect(logic.values.composerDrafts['footer']).toEqual(DRAFT_CONTENT)
    })
})

describe('commentsLogic linked Slack threads', () => {
    let logic: ReturnType<typeof commentsLogic.build>
    let results: Record<string, any>[]
    let listStatus: number
    let rootStatus: number
    let rootState: string
    let rootRequests: string[]

    const linkedRoot = (state: string): Record<string, any> => ({
        ...makeComment('linked-root'),
        item_context: { from_slack: true, slack_import_state: state },
    })

    beforeEach(() => {
        results = []
        listStatus = 200
        rootStatus = 200
        rootState = 'pending'
        rootRequests = []
        initKeaTests()
        useMocks({
            get: {
                '/api/projects/:team_id/comments': () => (listStatus === 200 ? [200, { results }] : [listStatus, {}]),
                '/api/projects/:team_id/comments/:id': ({ params }) => {
                    rootRequests.push(params.id as string)
                    if (rootStatus !== 200) {
                        return [rootStatus, {}]
                    }
                    return params.id === 'linked-root' ? [200, linkedRoot(rootState)] : [404, {}]
                },
                '/api/organizations/@current/members/': { results: [] },
            },
            patch: { '/api/projects/:team_id/comments/:id': [200, {}] },
        })
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.DISCUSSIONS_SLACK_SYNC]: true })
        logic = commentsLogic({ scope: ActivityScope.INSIGHT, item_id: '1' })
        logic.mount()
        jest.useFakeTimers()
    })

    afterEach(() => {
        jest.useRealTimers()
        jest.restoreAllMocks()
        logic.unmount()
    })

    it('leaves opening comments that fell off the page alone without the flag', async () => {
        featureFlagLogic.actions.setFeatureFlags([], {})
        results = [makeComment('reply', 'linked-root')]

        await expectLogic(logic, () => logic.actions.loadComments()).toDispatchActions(['loadCommentsSuccess'])

        expect(logic.values.comments?.map((c) => c.id)).toEqual(['reply'])
        expect(rootRequests).toEqual([])
    })

    it('reuses an opening comment already on screen once its import has finished', async () => {
        rootState = 'done'
        results = [makeComment('reply', 'linked-root')]
        await expectLogic(logic, () => logic.actions.loadComments()).toDispatchActions(['loadCommentsSuccess'])

        await expectLogic(logic, () => logic.actions.refreshComments()).toDispatchActions(['refreshCommentsSuccess'])

        expect(logic.values.comments?.map((c) => c.id).sort()).toEqual(['linked-root', 'reply'])
        expect(rootRequests).toEqual(['linked-root'])
    })

    it("fetches a thread's opening comment when its replies fill the newest page", async () => {
        // Imported history is dated from Slack, so a long thread's opening comment is older than its replies.
        results = [makeComment('reply', 'linked-root'), makeComment('gone-reply', 'deleted-root')]

        await expectLogic(logic, () => logic.actions.loadComments()).toDispatchActions(['loadCommentsSuccess'])
        expect(logic.values.comments?.map((c) => c.id).sort()).toEqual(['gone-reply', 'linked-root', 'reply'])

        // A deleted opening comment isn't asked for again on the next refresh.
        await expectLogic(logic, () => logic.actions.refreshComments()).toDispatchActions(['refreshCommentsSuccess'])
        expect(rootRequests.sort()).toEqual(['deleted-root', 'linked-root', 'linked-root'])
    })

    it('fetches an opening comment again once its deletion is undone', async () => {
        const infoSpy = jest.spyOn(lemonToast, 'info')
        results = [makeComment('reply', 'linked-root')]
        await expectLogic(logic, () => logic.actions.loadComments()).toDispatchActions(['loadCommentsSuccess'])
        const root = logic.values.comments!.find((c) => c.id === 'linked-root')!

        await expectLogic(logic, () => logic.actions.deleteComment(root)).toDispatchActions(['deleteCommentSuccess'])
        // A refresh while it's deleted remembers it as gone.
        rootStatus = 404
        await expectLogic(logic, () => logic.actions.refreshComments()).toDispatchActions(['refreshCommentsSuccess'])

        rootStatus = 200
        await infoSpy.mock.calls[0][1]?.button?.action()
        await expectLogic(logic, () => logic.actions.refreshComments()).toDispatchActions(['refreshCommentsSuccess'])
        expect(logic.values.comments?.map((c) => c.id).sort()).toEqual(['linked-root', 'reply'])
    })

    it('still shows the discussion when an opening comment fails to load, and keeps refreshing the import', async () => {
        results = [makeComment('reply', 'linked-root'), makeComment('other-reply', 'unreachable-root')]
        rootStatus = 502
        await expectLogic(logic, () => logic.actions.loadComments()).toDispatchActions(['loadCommentsSuccess'])
        expect(logic.values.comments?.map((c) => c.id).sort()).toEqual(['other-reply', 'reply'])

        rootStatus = 200
        await expectLogic(logic, () => logic.actions.refreshComments()).toDispatchActions(['refreshCommentsSuccess'])
        // A copy on screen outlives a later failure, so the pending one keeps its note and its refreshes.
        rootStatus = 502
        jest.advanceTimersByTime(5000)
        await expectLogic(logic).toDispatchActions(['refreshComments', 'refreshCommentsSuccess'])
        expect(logic.values.comments?.map((c) => c.id).sort()).toEqual(['linked-root', 'other-reply', 'reply'])
        jest.advanceTimersByTime(10_000)
        await expectLogic(logic).toDispatchActions(['refreshComments'])
    })

    it('refreshes while a linked thread imports, waiting longer each time, and stops once it has', async () => {
        results = [linkedRoot('pending')]
        await expectLogic(logic, () => logic.actions.loadComments()).toDispatchActions(['loadCommentsSuccess'])

        jest.advanceTimersByTime(5000)
        await expectLogic(logic).toDispatchActions(['refreshComments', 'refreshCommentsSuccess'])
        // The next wait is twice as long.
        jest.advanceTimersByTime(5000)
        await expectLogic(logic).toNotHaveDispatchedActions(['refreshComments'])
        results = [linkedRoot('done')]
        jest.advanceTimersByTime(5000)
        await expectLogic(logic).toDispatchActions(['refreshComments', 'refreshCommentsSuccess'])
        expect(logic.values.comments?.[0].item_context?.slack_import_state).toBe('done')

        jest.advanceTimersByTime(60_000)
        await expectLogic(logic).toNotHaveDispatchedActions(['refreshComments'])
    })

    it('stops refreshing after a refresh fails, which already shows an error', async () => {
        results = [linkedRoot('pending')]
        await expectLogic(logic, () => logic.actions.loadComments()).toDispatchActions(['loadCommentsSuccess'])

        listStatus = 500
        jest.advanceTimersByTime(5000)
        await expectLogic(logic).toDispatchActions(['refreshComments', 'refreshCommentsFailure'])

        jest.advanceTimersByTime(60_000)
        await expectLogic(logic).toNotHaveDispatchedActions(['refreshComments'])
    })

    it("doesn't count refreshes from elsewhere, like a ticket page's own, toward the limit", async () => {
        results = [linkedRoot('pending')]
        await expectLogic(logic, () => logic.actions.loadComments()).toDispatchActions(['loadCommentsSuccess'])
        for (let i = 0; i <= SLACK_IMPORT_POLL_LIMIT; i++) {
            await expectLogic(logic, () => logic.actions.refreshComments()).toDispatchActions([
                'refreshCommentsSuccess',
            ])
        }

        jest.advanceTimersByTime(5000)
        await expectLogic(logic).toDispatchActions(['refreshComments', 'refreshCommentsSuccess'])
    })

    it('gives a newly linked thread its own refreshes after an older one used them up', async () => {
        results = [linkedRoot('pending')]
        await expectLogic(logic, () => logic.actions.loadComments()).toDispatchActions(['loadCommentsSuccess'])
        for (let i = 0; i < SLACK_IMPORT_POLL_LIMIT; i++) {
            jest.advanceTimersByTime(60_000)
            await expectLogic(logic).toDispatchActions(['refreshCommentsSuccess'])
        }
        jest.advanceTimersByTime(60_000)
        await expectLogic(logic).toNotHaveDispatchedActions(['refreshComments'])

        await expectLogic(logic, () => logic.actions.slackThreadLinked()).toDispatchActions(['refreshCommentsSuccess'])
        jest.advanceTimersByTime(5000)
        await expectLogic(logic).toDispatchActions(['refreshComments'])
    })
})

describe('commentsLogic unlinkSlackThread', () => {
    let logic: ReturnType<typeof commentsLogic.build>
    let unlinkedId: string | null

    beforeEach(() => {
        unlinkedId = null
        initKeaTests()
        useMocks({
            get: {
                '/api/projects/:team_id/comments': {
                    results: [makeComment('linked-root'), makeComment('reply', 'linked-root'), makeComment('other')],
                },
                '/api/organizations/@current/members/': { results: [] },
            },
            post: {
                '/api/projects/:team_id/comments/:id/unlink_slack_thread': ({ params }) => {
                    unlinkedId = params.id as string
                    return [204]
                },
            },
        })
        logic = commentsLogic({ scope: ActivityScope.INSIGHT, item_id: '1' })
        logic.mount()
    })

    it('removes the linked thread and its replies in place, leaving the reader where they were', async () => {
        await expectLogic(logic, () => logic.actions.loadComments()).toDispatchActions(['loadCommentsSuccess'])
        const root = logic.values.comments!.find((c) => c.id === 'linked-root')!

        await expectLogic(logic, () => logic.actions.unlinkSlackThread(root))
            .toDispatchActions(['unlinkSlackThreadSuccess'])
            .toNotHaveDispatchedActions([sidePanelDiscussionLogic.actionTypes.scrollToLastComment])

        expect(unlinkedId).toBe('linked-root')
        expect(logic.values.comments?.map((c) => c.id)).toEqual(['other'])
    })

    it('closes a reply or an edit that was on the unlinked thread', async () => {
        await expectLogic(logic, () => logic.actions.loadComments()).toDispatchActions(['loadCommentsSuccess'])
        const root = logic.values.comments!.find((c) => c.id === 'linked-root')!
        const reply = logic.values.comments!.find((c) => c.id === 'reply')!
        logic.actions.setReplyingComment('linked-root')
        logic.actions.setEditingComment(reply)

        await expectLogic(logic, () => logic.actions.unlinkSlackThread(root))
            .toDispatchActions(['unlinkSlackThreadSuccess'])
            .toMatchValues({ replyingCommentId: null, editingComment: null })
        expect(logic.values.comments?.map((c) => c.id)).toEqual(['other'])
    })
})
