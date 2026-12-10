import type { ReactElement } from 'react'
import { Text, View } from 'react-native'

import type { ReportAiAction } from '@/features/aiActions/model'
import { useMobileLiquidGlass } from '@/lib/featureFlags'
import type { ActionBarState, ReportActions, ReportView } from '@/model/types'
import { createStyles } from '@/ui/theme'
import { layout, radii, type } from '@/ui/tokens'
import { useAppLayout } from '@/ui/useAppLayout'
import { bottomOffset, useScreenInsets } from '@/ui/useScreenInsets'

import { AgentStatusCard } from './AgentStatusCard'
import { DecisionRequest } from './DecisionRequest'
import { HandoffSplitButton } from './HandoffSplitButton'
import { useHandoffEntry } from './hooks'
import { PullRequestCard, type PullRequestLink } from './PullRequestCard'
import { ReportFooterActions } from './ReportFooterActions'
import type { HandoffAnswer } from './types'

export type TaskChatEntry = 'status_card' | 'decided_card' | 'pr_card'

interface ActionBarProps {
    report: ReportView
    state: ActionBarState
    answer?: HandoffAnswer
    notice?: string
    actions: ReportActions
    onOpenHandoff: () => void
    onReassign: () => void
    onResolve: () => void
    onDismiss: () => void
    onChat: () => void
    onTaskChat?: (entry: TaskChatEntry) => void
    aiActions?: readonly ReportAiAction[]
    onAiAction?: (action: ReportAiAction) => void
}

export function ActionBar({
    report,
    state,
    answer,
    notice,
    actions,
    onOpenHandoff,
    onReassign,
    onResolve,
    onDismiss,
    onChat,
    onTaskChat,
    aiActions,
    onAiAction,
}: ActionBarProps): ReactElement {
    const styles = useStyles()
    const insets = useScreenInsets()
    const { rail } = useAppLayout()
    const glass = useMobileLiquidGlass()
    const bottomPadding =
        rail && Math.max(insets.left, insets.right) > insets.bottom ? layout.minBottomPadding : bottomOffset(insets, 38)
    const unstartedTaskId =
        useHandoffEntry(report.id)?.unstartedTaskId ??
        (report.task?.status === 'not_started' && !report.task.runId ? report.task.taskId : undefined)
    const assignee = report.work.assignee
    const canRetry = Boolean(
        unstartedTaskId &&
            !report.task?.runId &&
            (!assignee || (assignee.kind === 'task' && assignee.taskId === unstartedTaskId)) &&
            report.canAct !== false &&
            report.status !== 'resolved' &&
            report.work.state !== 'done'
    )
    const showHandoff = state.showHandoff || canRetry
    const hasPullRequests = state.pullRequests.length > 0
    const activity = state.activity
    const taskChatFrom = (entry: TaskChatEntry): (() => void) | undefined =>
        onTaskChat && !hasPullRequests ? () => onTaskChat(entry) : undefined
    const footerState = state.request
        ? 'decision'
        : hasPullRequests
          ? 'pr_ready'
          : state.answer
            ? 'decided'
            : showHandoff
              ? 'idle'
              : activity
                ? 'handed'
                : 'resolved'
    const activityContent = (
        <>
            {activity ? (
                <AgentStatusCard
                    title={activity.title}
                    meta={activity.meta}
                    tone={activity.tone}
                    onOpenChat={taskChatFrom('status_card')}
                    testID={activity.tone === 'stopped' ? 'agent-stopped-card' : 'agent-status-card'}
                />
            ) : null}
            {state.answer ? (
                <AgentStatusCard
                    title={state.answer.text}
                    meta={state.answer.meta}
                    tone="idle"
                    onOpenChat={taskChatFrom('decided_card')}
                    {...(answer?.canUndo ? { onUndo: () => void actions.undoDecision() } : {})}
                    testID="decided-card"
                />
            ) : null}
            {state.request ? (
                <DecisionRequest
                    key={state.request.id}
                    question={state.request}
                    reportId={report.id}
                    pending={actions.pending.answer}
                    onAnswer={(input) => void actions.answerDecision(input)}
                    notice={notice}
                />
            ) : null}
        </>
    )

    const footer = (link?: PullRequestLink): ReactElement => (
        <>
            {showHandoff ? (
                <HandoffSplitButton
                    report={report}
                    glass={glass}
                    onHandOff={() => void actions.handOff()}
                    onOpenPicker={onOpenHandoff}
                    pending={actions.pending.handOff}
                />
            ) : null}
            <ReportFooterActions
                key={report.id}
                aiActions={aiActions}
                onAiAction={onAiAction}
                showHandoff={showHandoff}
                glass={glass}
                awaitingDecision={!!state.request}
                suggestResolve={
                    hasPullRequests &&
                    state.pullRequests.every((pr) => pr.state === 'merged') &&
                    report.canAct !== false &&
                    report.status !== 'resolved' &&
                    report.work.state !== 'done'
                }
                pullRequest={link}
                onTaskChat={hasPullRequests && onTaskChat ? () => onTaskChat('pr_card') : undefined}
                onChat={onChat}
                onReassign={onReassign}
                onResolve={onResolve}
                onDismiss={onDismiss}
            />
        </>
    )
    return (
        <View
            style={[styles.bar, glass && styles.glassBar, { paddingBottom: bottomPadding }]}
            testID={`action-bar-${footerState}`}
        >
            {notice ? (
                <Text style={styles.notice} accessibilityRole="alert" testID="handoff-notice">
                    {notice}
                </Text>
            ) : null}
            {hasPullRequests ? (
                <PullRequestCard pullRequests={state.pullRequests} renderFooter={footer} reportId={report.id}>
                    {activity || state.request || state.answer ? activityContent : null}
                </PullRequestCard>
            ) : activity || state.request || state.answer ? (
                <View style={styles.panel}>{activityContent}</View>
            ) : null}
            {!hasPullRequests ? footer() : null}
        </View>
    )
}

const useStyles = createStyles(({ colors }) => ({
    bar: {
        backgroundColor: colors.background,
        paddingTop: 10,
        paddingHorizontal: layout.actionBarGutter,
        gap: 10,
        borderTopWidth: 1,
        borderTopColor: colors.footerHairline,
    },
    glassBar: { borderTopColor: 'transparent' },
    panel: {
        borderWidth: 1,
        borderColor: colors.hairline,
        borderRadius: radii.card,
        overflow: 'hidden',
        backgroundColor: colors.surface,
    },
    notice: { ...type.metaSmall, color: colors.orange, paddingHorizontal: 4 },
}))
