import { forwardRef, type ReactElement } from 'react'
import { ActivityIndicator, TextInput, type TextInputInstance, View } from 'react-native'

import { ArrowUpIcon } from '@/ui/icons/ArrowUpIcon'
import { Pressable44 } from '@/ui/Pressable44'
import { createStyles, useTheme } from '@/ui/theme'
import { iconSizes, inputReset, radii, type } from '@/ui/tokens'

import {
    ChatComposerChrome,
    ComposerInputRow,
    ExpandComposerButton,
    FullComposerOnly,
    useComposerField,
} from '../GlassChatComposer'

interface ClassicComposerProps {
    text: string
    onChangeText: (text: string) => void
    onSend: () => void
    onStop: () => void
    /** Set while the composer floats over a tab. It opens the full chat with the draft. */
    onExpand?: () => void
    disabled: boolean
    working: boolean
    stopping: boolean
}

export const ClassicComposer = forwardRef<TextInputInstance, ClassicComposerProps>(function ClassicComposer(
    { text, onChangeText, onSend, onStop, onExpand, disabled, working, stopping },
    ref
): ReactElement {
    const { colors, shadows, scheme } = useTheme()
    const styles = useStyles()
    const canSend = !disabled && !working && text.trim().length > 0
    const field = useComposerField(onExpand !== undefined)
    const sendButton = (
        <Pressable44
            onPress={onSend}
            disabled={!canSend}
            accessibilityLabel="Send"
            accessibilityState={{ disabled: !canSend }}
            style={[styles.send, !canSend && styles.disabled]}
            testID="chat-send"
        >
            <ArrowUpIcon size={iconSizes.control} color={canSend ? colors.onInk : colors.secondary} />
        </Pressable44>
    )
    const sendOrStop = working ? (
        <Pressable44
            onPress={onStop}
            disabled={stopping}
            accessibilityLabel="Stop the reply"
            accessibilityState={{ disabled: stopping }}
            style={styles.send}
            testID="chat-stop"
        >
            {stopping ? <ActivityIndicator color={colors.white} /> : <View style={styles.stopSquare} />}
        </Pressable44>
    ) : (
        sendButton
    )
    return (
        <ChatComposerChrome
            field={field}
            style={styles.card}
            solidStyle={[styles.solidCard, shadows.popover]}
            contentStyle={styles.content}
        >
            <ComposerInputRow
                field={field}
                leading={<View style={styles.lead} />}
                trailing={
                    onExpand ? (
                        <>
                            <ExpandComposerButton onPress={onExpand} />
                            {sendOrStop}
                        </>
                    ) : null
                }
            >
                <TextInput
                    ref={ref}
                    value={text}
                    onChangeText={onChangeText}
                    placeholderTextColor={colors.tertiary}
                    accessibilityLabel="Message"
                    keyboardAppearance={scheme}
                    multiline
                    returnKeyType="send"
                    submitBehavior="submit"
                    onSubmitEditing={() => canSend && onSend()}
                    style={[styles.input, field.inputStyle]}
                    testID="chat-input"
                    {...field.input}
                />
            </ComposerInputRow>
            <FullComposerOnly field={field}>
                <View style={styles.toolbar}>{sendOrStop}</View>
            </FullComposerOnly>
        </ChatComposerChrome>
    )
})

const useStyles = createStyles(({ colors }) => ({
    card: {
        marginHorizontal: 10,
        marginBottom: 10,
        borderWidth: 1,
        borderRadius: radii.softCard,
    },
    solidCard: { borderColor: colors.hairline, backgroundColor: colors.surface },
    content: { padding: 12, gap: 10 },
    lead: { width: 10 },
    input: { ...inputReset, ...type.input, color: colors.ink, minHeight: 40, maxHeight: 120 },
    toolbar: { alignItems: 'flex-end' },
    send: {
        width: 40,
        height: 40,
        borderRadius: radii.pill,
        backgroundColor: colors.ink,
        alignItems: 'center',
        justifyContent: 'center',
    },
    disabled: { backgroundColor: colors.disabledFill },
    stopSquare: { width: 12, height: 12, borderRadius: 2, backgroundColor: colors.surface },
}))
