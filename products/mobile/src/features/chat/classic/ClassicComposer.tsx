import { forwardRef, type ReactElement, useState } from 'react'
import { ActivityIndicator, TextInput, type TextInputInstance, View } from 'react-native'

import { ArrowUpIcon } from '@/ui/icons/ArrowUpIcon'
import { Pressable44 } from '@/ui/Pressable44'
import { createStyles, useTheme } from '@/ui/theme'
import { iconSizes, inputReset, radii, type } from '@/ui/tokens'
import { ChatComposerChrome, ExpandComposerButton } from '../GlassChatComposer'

interface ClassicComposerProps {
    text: string
    onChangeText: (text: string) => void
    onSend: () => void
    onStop: () => void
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
    const [focused, setFocused] = useState(false)
    const floating = onExpand !== undefined
    const canSend = !disabled && !working && text.trim().length > 0
    return (
        <ChatComposerChrome
            floating={floating}
            focused={focused}
            style={floating ? styles.glassCard : [styles.card, shadows.popover]}
            contentStyle={floating ? styles.glassContent : styles.content}
        >
            {onExpand ? <ExpandComposerButton onPress={onExpand} /> : null}
            <TextInput
                ref={ref}
                value={text}
                onChangeText={onChangeText}
                onFocus={floating ? () => setFocused(true) : undefined}
                onBlur={floating ? () => setFocused(false) : undefined}
                placeholder={floating ? 'Ask PostHog anything…' : 'Ask anything…'}
                placeholderTextColor={colors.tertiary}
                accessibilityLabel="Message"
                keyboardAppearance={scheme}
                selectionColor={floating ? colors.accent : undefined}
                cursorColor={floating ? colors.accent : undefined}
                multiline
                returnKeyType="send"
                submitBehavior="submit"
                onSubmitEditing={() => canSend && onSend()}
                style={[styles.input, floating && styles.inputFloating]}
                testID="chat-input"
            />
            <View style={styles.toolbar}>
                {working ? (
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
                )}
            </View>
        </ChatComposerChrome>
    )
})

const useStyles = createStyles(({ colors }) => ({
    card: {
        marginHorizontal: 10,
        marginBottom: 10,
        borderWidth: 1,
        borderColor: colors.hairline,
        borderRadius: radii.softCard,
        backgroundColor: colors.surface,
    },
    content: {
        padding: 12,
        gap: 10,
    },
    glassCard: {
        marginHorizontal: 12,
        marginBottom: 8,
    },
    glassContent: {
        flexDirection: 'row',
        alignItems: 'center',
        minHeight: 58,
        gap: 4,
        paddingHorizontal: 8,
        paddingVertical: 8,
    },
    inputFloating: { flex: 1, minWidth: 0, paddingHorizontal: 4, paddingVertical: 8 },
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
