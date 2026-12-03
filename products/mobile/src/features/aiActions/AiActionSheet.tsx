import { type ReactElement, useEffect, useState } from 'react'
import { ActivityIndicator, ScrollView, Text, View } from 'react-native'

import { BottomSheet } from '@/ui/BottomSheet'
import { Pressable44 } from '@/ui/Pressable44'
import { createStyles, useColors } from '@/ui/theme'
import { radii, type } from '@/ui/tokens'

import type { ReportAiAction, ReportAiActionKind } from './model'

interface ActionCopy {
    title: string
    description: string
    confirm: string
}

const COPY: Record<ReportAiActionKind, Omit<ActionCopy, 'title'>> = {
    get_it_merged: {
        description:
            "PostHog fixes failing CI and merge conflicts on the approved pull request, then merges it with the repository's merge process.",
        confirm: 'Get it merged',
    },
    make_it_green: {
        description:
            'PostHog fixes the failing checks and merge conflicts on the pull request, then stops. You review and merge it.',
        confirm: 'Make it green',
    },
    resolve_conflicts: {
        description:
            'PostHog updates the pull request from its base branch and resolves the conflicts, then stops. It does not merge.',
        confirm: 'Resolve conflicts',
    },
    suggested_prompt: {
        description: 'PostHog answers this in a new task that has the report attached.',
        confirm: 'Ask PostHog',
    },
}

export function aiActionCopy(action: ReportAiAction): ActionCopy {
    const copy = COPY[action.kind]
    return { ...copy, title: action.kind === 'suggested_prompt' ? 'Ask PostHog' : action.label }
}

interface AiActionSheetProps {
    /** The sheet keeps the last action while it animates closed. */
    action: ReportAiAction | undefined
    visible: boolean
    onClose: () => void
    /** A rejection keeps the sheet open with the error under the title. */
    onConfirm: (action: ReportAiAction) => Promise<void>
}

export function AiActionSheet({ action, visible, onClose, onConfirm }: AiActionSheetProps): ReactElement | null {
    const colors = useColors()
    const styles = useStyles()
    const [pending, setPending] = useState(false)
    const [error, setError] = useState<string | undefined>(undefined)

    useEffect(() => {
        if (visible) {
            setPending(false)
            setError(undefined)
        }
    }, [visible])

    if (!action) {
        return null
    }
    const copy = aiActionCopy(action)
    const confirm = (): void => {
        if (pending) {
            return
        }
        setPending(true)
        setError(undefined)
        onConfirm(action)
            .catch((confirmError: unknown) => setError((confirmError as Error).message))
            .finally(() => setPending(false))
    }

    return (
        <BottomSheet
            visible={visible}
            onClose={onClose}
            paddingHorizontal={20}
            accessibilityLabel={copy.title}
            testID="ai-action-sheet"
        >
            <Text style={styles.title} accessibilityRole="header">
                {copy.title}
            </Text>
            <Text style={styles.description}>{copy.description}</Text>
            {error ? (
                <Text style={styles.error} accessibilityRole="alert" testID="ai-action-error">
                    {error}
                </Text>
            ) : null}
            <Text style={styles.fieldLabel}>Request</Text>
            <ScrollView style={styles.request} contentContainerStyle={styles.requestContent}>
                <Text style={styles.requestText} selectable testID="ai-action-request">
                    {action.text}
                </Text>
            </ScrollView>
            <Text style={styles.note}>
                The agent works in the background. When it needs a decision, it stops and adds a note to the report.
            </Text>
            <Pressable44
                onPress={confirm}
                disabled={pending}
                haptic="light"
                accessibilityState={{ busy: pending, disabled: pending }}
                pressedBackground={colors.accentHover}
                style={styles.confirm}
                testID="ai-action-confirm"
            >
                {pending ? <ActivityIndicator size="small" color={colors.onAccent} /> : null}
                <Text style={styles.confirmText}>{copy.confirm}</Text>
            </Pressable44>
            <View style={styles.cancelRow}>
                <Pressable44 onPress={onClose} style={styles.cancel} testID="ai-action-cancel">
                    <Text style={styles.cancelText}>Cancel</Text>
                </Pressable44>
            </View>
        </BottomSheet>
    )
}

const useStyles = createStyles(({ colors }) => ({
    title: {
        ...type.sheetTitle,
        color: colors.ink,
        marginTop: 18,
        paddingHorizontal: 4,
    },
    description: {
        ...type.metaSmall,
        color: colors.muted,
        marginTop: 6,
        paddingHorizontal: 4,
    },
    error: {
        ...type.metaSmall,
        color: colors.orange,
        marginTop: 8,
        paddingHorizontal: 4,
    },
    fieldLabel: {
        ...type.eyebrow,
        color: colors.tertiary,
        textTransform: 'uppercase',
        marginTop: 18,
        paddingHorizontal: 4,
    },
    request: {
        marginTop: 8,
        maxHeight: 160,
        borderWidth: 1,
        borderColor: colors.hairline,
        borderRadius: radii.card,
        backgroundColor: colors.background,
    },
    requestContent: {
        padding: 14,
    },
    requestText: {
        ...type.bodySmall,
        color: colors.ink,
    },
    note: {
        ...type.meta,
        color: colors.tertiary,
        marginTop: 10,
        paddingHorizontal: 4,
    },
    confirm: {
        marginTop: 16,
        height: 52,
        flexDirection: 'row',
        gap: 10,
        borderRadius: radii.pill,
        alignItems: 'center',
        justifyContent: 'center',
        backgroundColor: colors.accent,
    },
    confirmText: {
        ...type.button,
        color: colors.onAccent,
    },
    cancelRow: {
        alignItems: 'center',
        marginTop: 4,
    },
    cancel: {
        minHeight: 44,
        paddingHorizontal: 20,
        alignItems: 'center',
        justifyContent: 'center',
    },
    cancelText: {
        ...type.button,
        color: colors.muted,
    },
}))
