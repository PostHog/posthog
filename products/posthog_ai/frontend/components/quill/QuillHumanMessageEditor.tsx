import { Button, ChatBubble, ChatBubbleContent, ChatMessage, ChatMessageContent } from '@posthog/quill-primitives'

import { handleMessageEditorKeyDown } from '../../utils/messageEditorKeys'
import { BubbleTextarea } from '../BubbleTextarea'
import type { HumanMessageEditorProps } from '../HumanMessageEditor'

export function QuillHumanMessageEditor({
    value,
    onChange,
    onSave,
    onCancel,
    saving,
    error,
    saveDisabledReason,
    notice,
    noticeLoadingText,
}: HumanMessageEditorProps): JSX.Element {
    return (
        <ChatMessage align="end" data-attr="posthog-ai-human-message-editor">
            <ChatMessageContent className="items-end gap-2">
                <ChatBubble
                    align="end"
                    className="rounded-lg focus-within:ring-2 focus-within:ring-ring/30 focus-within:rounded-lg"
                >
                    <ChatBubbleContent>
                        <BubbleTextarea
                            value={value}
                            onChange={onChange}
                            onKeyDown={(event) =>
                                handleMessageEditorKeyDown(event, {
                                    onSave: () => !saveDisabledReason && onSave(),
                                    onCancel: () => onCancel('escape'),
                                })
                            }
                            disabled={saving}
                        />
                    </ChatBubbleContent>
                </ChatBubble>
                {noticeLoadingText ? (
                    <div className="max-w-4/5 text-right text-muted-foreground text-xs">{noticeLoadingText}</div>
                ) : (
                    notice && <div className="max-w-4/5 text-right text-muted-foreground text-xs">{notice}</div>
                )}
                {error && <div className="max-w-4/5 text-right text-destructive-foreground text-xs">{error}</div>}
                <div className="flex flex-wrap justify-end gap-1">
                    <Button
                        variant="outline"
                        size="sm"
                        onClick={() => onCancel('button')}
                        disabled={saving}
                        data-attr="posthog-ai-human-message-edit-cancel"
                    >
                        Cancel
                    </Button>
                    <Button
                        variant="primary"
                        size="sm"
                        onClick={onSave}
                        loading={saving}
                        disabled={!!saveDisabledReason}
                        data-attr="posthog-ai-human-message-edit-save"
                    >
                        Save
                    </Button>
                </div>
            </ChatMessageContent>
        </ChatMessage>
    )
}
