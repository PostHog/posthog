import { Meta, StoryObj } from '@storybook/react'
import { useActions } from 'kea'

import { FEATURE_FLAGS } from 'lib/constants'
import { useOnMountEffect } from 'lib/hooks/useOnMountEffect'

import { mswDecorator } from '~/mocks/browser'
import { ActivityScope } from '~/types'

import discussionsJson from './__mocks__/discussions.json'
import { linkedSlackThread } from './__mocks__/linkedSlackThread'
import { CommentComposer } from './CommentComposer'
import { CommentsList } from './CommentsList'
import { CommentsLogicProps, commentsLogic } from './commentsLogic'
import { linkSlackThreadLogic } from './linkSlackThreadLogic'

const LOGIC_PROPS: CommentsLogicProps = { scope: ActivityScope.INSIGHT, item_id: '12345' }

type StoryArgs = { replyingTo?: string; linkingSlackThread?: boolean; narrow?: boolean }

function DiscussionsPanel({ replyingTo, linkingSlackThread, narrow }: StoryArgs): JSX.Element {
    const { setReplyingComment } = useActions(commentsLogic(LOGIC_PROPS))
    const { openModal: openLinkSlackThread } = useActions(linkSlackThreadLogic(LOGIC_PROPS))

    useOnMountEffect(() => {
        if (replyingTo) {
            setReplyingComment(replyingTo)
        }
        if (linkingSlackThread) {
            openLinkSlackThread()
        }
    })

    return (
        // narrow pins the discussion panel's 330px minimum, where the composer's buttons have to wrap.
        <div className={`${narrow ? 'w-[330px]' : 'w-120'} max-w-full flex flex-col gap-2`}>
            <CommentsList {...LOGIC_PROPS} />
            <CommentComposer {...LOGIC_PROPS} />
        </div>
    )
}

const meta: Meta<StoryArgs> = {
    title: 'Scenes-App/Discussions',
    parameters: {
        layout: 'padded',
        viewMode: 'story',
        mockDate: '2025-10-10', // To stabilize relative dates
    },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/comments': discussionsJson,
            },
        }),
    ],
    render: (args) => <DiscussionsPanel {...args} />,
}
export default meta

type Story = StoryObj<StoryArgs>

export const Threads: Story = {}

export const ReplyingToThread: Story = {
    args: { replyingTo: 'thread-0001' },
}

export const LinkedSlackThread: Story = {
    args: { narrow: true },
    parameters: { featureFlags: [FEATURE_FLAGS.DISCUSSIONS_SLACK_SYNC] },
    decorators: [mswDecorator({ get: { '/api/projects/:team_id/comments': linkedSlackThread('pending') } })],
}

export const LinkedSlackThreadImportFailed: Story = {
    parameters: { featureFlags: [FEATURE_FLAGS.DISCUSSIONS_SLACK_SYNC] },
    decorators: [mswDecorator({ get: { '/api/projects/:team_id/comments': linkedSlackThread('failed') } })],
}

export const LinkSlackThreadModal: Story = {
    args: { linkingSlackThread: true },
    parameters: { featureFlags: [FEATURE_FLAGS.DISCUSSIONS_SLACK_SYNC] },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/integrations': {
                    results: [{ id: 1, kind: 'slack', display_name: 'PostHog', config: {}, errors: null }],
                },
            },
        }),
    ],
}
