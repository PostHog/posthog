import type { ReactElement } from 'react'
import { ScrollView, Text } from 'react-native'

import { GitBranchIcon } from '@/ui/icons/GitBranchIcon'
import { SparklesIcon } from '@/ui/icons/SparklesIcon'
import { Pressable44 } from '@/ui/Pressable44'
import { createStyles, useColors } from '@/ui/theme'
import { layout, radii } from '@/ui/tokens'

import { isPullRequestAction, type ReportAiAction } from './model'

interface AiActionsRowProps {
    actions: readonly ReportAiAction[]
    onPress: (action: ReportAiAction) => void
}

/** One scrolling row of agent actions above the footer buttons. Pull request actions come first. */
export function AiActionsRow({ actions, onPress }: AiActionsRowProps): ReactElement {
    const colors = useColors()
    const styles = useStyles()
    return (
        <ScrollView
            horizontal
            showsHorizontalScrollIndicator={false}
            keyboardShouldPersistTaps="handled"
            style={styles.scroll}
            contentContainerStyle={styles.content}
            accessibilityLabel="Ask PostHog AI"
            testID="ai-actions-row"
        >
            {actions.map((action) => {
                const pullRequest = isPullRequestAction(action.kind)
                return (
                    <Pressable44
                        key={action.key}
                        onPress={() => onPress(action)}
                        haptic="selection"
                        accessibilityRole="button"
                        accessibilityLabel={action.label}
                        pressedBackground={colors.background}
                        style={[styles.chip, pullRequest && styles.pullRequestChip]}
                        testID={`ai-action-${action.key}`}
                    >
                        {pullRequest ? (
                            <GitBranchIcon size={15} color={colors.accent} strokeWidth={2} />
                        ) : (
                            <SparklesIcon size={15} color={colors.muted} strokeWidth={2} />
                        )}
                        <Text style={[styles.label, pullRequest && styles.pullRequestLabel]} numberOfLines={1}>
                            {action.label}
                        </Text>
                    </Pressable44>
                )
            })}
        </ScrollView>
    )
}

const useStyles = createStyles(({ colors }) => ({
    // The row runs under the bar's gutters, so a long list scrolls from edge to edge.
    scroll: {
        flexGrow: 0,
        marginHorizontal: -layout.actionBarGutter,
    },
    content: {
        flexDirection: 'row',
        gap: 8,
        paddingHorizontal: layout.actionBarGutter,
    },
    chip: {
        flexDirection: 'row',
        alignItems: 'center',
        gap: 6,
        height: 38,
        maxWidth: 280,
        paddingHorizontal: 13,
        borderWidth: 1,
        borderColor: colors.hairline,
        borderRadius: radii.pill,
        backgroundColor: colors.surface,
    },
    pullRequestChip: {
        borderColor: colors.orangeLight,
    },
    label: {
        fontSize: 14,
        lineHeight: 19,
        fontWeight: '500',
        color: colors.ink,
        flexShrink: 1,
    },
    pullRequestLabel: {
        fontWeight: '600',
    },
}))
