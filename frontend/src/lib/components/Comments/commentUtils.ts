import { richContentToText } from 'lib/components/RichContentEditor/richContentText'
import { JSONContent } from 'lib/components/RichContentEditor/types'
import { dayjs } from 'lib/dayjs'
import { urls } from 'scenes/urls'

import { ActivityScope, CommentType } from '~/types'

export interface RecordingLinkInfo {
    recordingId: string
    unixTimestampMillis: number | undefined
    url: string
}

export type RecordingCommentTarget = {
    scope: ActivityScope | string
    item_id?: string | null
    item_context?: { time_in_recording?: string | null } | null
}

export function getRecordingLinkInfo(comment: RecordingCommentTarget): RecordingLinkInfo | null {
    const isRecordingComment = comment.scope === ActivityScope.REPLAY || comment.scope === ActivityScope.RECORDING
    if (!isRecordingComment || !comment.item_id) {
        return null
    }
    const timeInRecording = comment.item_context?.time_in_recording
    const unixTimestampMillis = timeInRecording ? dayjs(timeInRecording).valueOf() : undefined
    const url = urls.replaySingle(comment.item_id, unixTimestampMillis ? { unixTimestampMillis } : undefined)
    return {
        recordingId: comment.item_id,
        unixTimestampMillis,
        url,
    }
}

/** Scopes whose discussions never mirror to Slack, because a Slack channel cannot apply their access checks. */
const SCOPES_WITHOUT_SLACK_SYNC: ReadonlySet<string> = new Set([ActivityScope.REPLAY_OBSERVATION])

export function scopeSyncsToSlack(scope: string): boolean {
    return !SCOPES_WITHOUT_SLACK_SYNC.has(scope)
}

/** How far PostHog got copying a linked thread's earlier replies, kept on its opening comment. */
export type LinkedSlackThreadImport = 'pending' | 'done' | 'truncated' | 'failed'

// Said only while it matters; a finished import needs no word.
const LINKED_THREAD_IMPORT_NOTES: Record<LinkedSlackThreadImport, string | null> = {
    pending: 'Bringing in the earlier replies from Slack…',
    done: null,
    truncated: 'Only the earliest messages came in from Slack',
    failed: "The earlier replies didn't come in from Slack. Unlinking the thread and linking it again retries, but deletes the replies written here",
}

/** The note under a linked thread's opening comment about its earlier replies, or null when there's nothing to say. */
export function linkedSlackThreadImportNote(comment: Pick<CommentType, 'item_context'>): string | null {
    // Only a linked thread's opening comment carries an import state; PostHog sets it and nothing else can.
    const importState: LinkedSlackThreadImport | undefined = comment.item_context?.slack_import_state
    return (importState && LINKED_THREAD_IMPORT_NOTES[importState]) || null
}

export function getCommentText(comment: { content?: string | null; rich_content?: JSONContent | null }): string {
    // This is only temporary until all comments are backfilled to rich content
    const content = comment.rich_content
        ? comment.rich_content
        : {
              type: 'doc',
              content: [
                  {
                      type: 'paragraph',
                      content: comment.content
                          ? [
                                {
                                    type: 'text',
                                    text: comment.content,
                                },
                            ]
                          : [],
                  },
              ],
          }

    return richContentToText(content, (id) => `@member:${id}`)
}

export function isViewingRecording(recordingId: string): boolean {
    const url = new URL(window.location.href)
    const pathMatch = url.pathname.match(/\/replay\/([^/?#]+)/)
    if (pathMatch && pathMatch[1] === recordingId) {
        return true
    }
    const sessionRecordingId =
        url.searchParams.get('sessionRecordingId') || url.hash.match(/sessionRecordingId=([^&]+)/)?.[1]
    return sessionRecordingId === recordingId
}

// Comments that came in from a synced Slack thread have no PostHog author; their Slack identity
// rides in item_context.
export function getCommentAuthorName(comment: CommentType): string {
    if (comment.created_by) {
        return comment.created_by.first_name ?? 'Unknown user'
    }
    if (comment.item_context?.from_slack) {
        return comment.item_context.slack_author_name ?? 'Slack user'
    }
    return 'Unknown user'
}
