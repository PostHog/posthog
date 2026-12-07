import { type ReactElement, useEffect, useMemo, useState } from 'react'
import { ActivityIndicator, Keyboard, ScrollView, Text, TextInput, View } from 'react-native'
import { Gesture, GestureDetector } from 'react-native-gesture-handler'
import { useReanimatedKeyboardAnimation } from 'react-native-keyboard-controller'
import { useMobileLiquidGlass } from '@/lib/featureFlags'
import { useAsyncAction } from '@/lib/useAsyncAction'
import { BottomSheet } from '@/ui/BottomSheet'
import { GlassBackdrop, glassPressStyle } from '@/ui/GlassSurface'
import { Pressable44 } from '@/ui/Pressable44'
import { createStyles, useColors } from '@/ui/theme'
import { inputReset, radii, type } from '@/ui/tokens'

import { MAX_ACTION_MESSAGE_LENGTH, type ReportAiAction } from './model'

interface AiActionSheetProps {
    /** The sheet keeps the last action while it animates closed. */
    action: ReportAiAction | undefined
    visible: boolean
    onClose: () => void
    /** A rejection keeps the sheet open with the error under the title. */
    onConfirm: (action: ReportAiAction, message: string) => Promise<void>
}

export function AiActionSheet({ action, visible, onClose, onConfirm }: AiActionSheetProps): ReactElement | null {
    const colors = useColors()
    const glass = useMobileLiquidGlass()
    const styles = useStyles()
    const [message, setMessage] = useState('')
    const [error, setError] = useState<string>()
    const keyboard = useReanimatedKeyboardAnimation()
    const scrollGesture = useMemo(() => Gesture.Native(), [])
    useEffect(() => {
        if (visible) {
            setMessage(action?.text ?? '')
            setError(undefined)
        }
    }, [visible, action])

    const text = message.trim()
    const sendsCustomText = action?.kind === 'suggested_prompt' || text !== action?.text
    const messageTooLong = sendsCustomText && text.length > MAX_ACTION_MESSAGE_LENGTH
    const send = useAsyncAction(async () => {
        if (!action || !text || messageTooLong) return
        Keyboard.dismiss()
        setError(undefined)
        try {
            await onConfirm(action, text)
        } catch (cause) {
            setError((cause as Error).message)
        }
    })
    if (!action) return null
    const disabled = send.pending || !text || messageTooLong
    const close = (): void => {
        if (!send.pending) {
            Keyboard.dismiss()
            onClose()
        }
    }
    return (
        <BottomSheet
            visible={visible}
            onClose={close}
            dismissible={!send.pending}
            keyboardHeight={keyboard.height}
            scrollGesture={scrollGesture}
            paddingHorizontal={20}
            accessibilityLabel="Ask PostHog AI"
            testID="ai-action-sheet"
        >
            <GestureDetector gesture={scrollGesture}>
                <ScrollView keyboardShouldPersistTaps="handled" bounces={false}>
                    <Text style={styles.title} accessibilityRole="header">
                        Ask PostHog AI
                    </Text>
                    <Text style={styles.description}>
                        {action.kind === 'suggested_prompt' ? 'About this report' : action.label}
                    </Text>
                    <TextInput
                        multiline
                        value={message}
                        onChangeText={setMessage}
                        editable={!send.pending}
                        maxLength={Math.max(MAX_ACTION_MESSAGE_LENGTH, action.text.length)}
                        accessibilityLabel="Message"
                        textAlignVertical="top"
                        style={[inputReset, styles.request]}
                        testID="ai-action-request"
                    />
                    {error ? (
                        <Text style={styles.error} accessibilityRole="alert">
                            {error}
                        </Text>
                    ) : null}
                    {messageTooLong ? <Text style={styles.error}>Use 2,000 characters or fewer.</Text> : null}
                    <Pressable44
                        onPress={() => void send.run()}
                        disabled={disabled}
                        haptic="light"
                        accessibilityState={{ busy: send.pending, disabled }}
                        pressedBackground={glass ? undefined : colors.accentHover}
                        pressedStyle={glass ? glassPressStyle : undefined}
                        style={[styles.confirm, !glass && styles.solidConfirm, disabled && styles.disabled]}
                        testID="ai-action-confirm"
                    >
                        {glass && !disabled ? <GlassBackdrop radius={26} variant="accent" /> : null}
                        {send.pending ? <ActivityIndicator size="small" color={colors.onAccent} /> : null}
                        <Text style={styles.confirmText}>Send message</Text>
                    </Pressable44>
                    <View style={styles.cancelRow}>
                        <Pressable44
                            onPress={close}
                            disabled={send.pending}
                            style={styles.cancel}
                            testID="ai-action-cancel"
                        >
                            <Text style={styles.cancelText}>Cancel</Text>
                        </Pressable44>
                    </View>
                </ScrollView>
            </GestureDetector>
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
    request: {
        ...type.body,
        color: colors.ink,
        backgroundColor: colors.background,
        minHeight: 96,
        maxHeight: 160,
        borderWidth: 1,
        borderColor: colors.border,
        borderRadius: radii.card,
        padding: 12,
        marginTop: 12,
    },
    disabled: { backgroundColor: colors.disabledFill },
    confirm: {
        marginTop: 16,
        height: 52,
        flexDirection: 'row',
        gap: 10,
        borderRadius: radii.pill,
        alignItems: 'center',
        justifyContent: 'center',
    },
    solidConfirm: { backgroundColor: colors.accent },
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
