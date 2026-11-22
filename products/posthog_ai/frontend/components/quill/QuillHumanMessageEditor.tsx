import { Button, ChatMessage, ChatMessageContent, Textarea } from '@posthog/quill-primitives'

import { handleMessageEditorKeyDown } from '../../utils/messageEditorKeys'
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
    originalText,
}: HumanMessageEditorProps): JSX.Element {
    return (
        <ChatMessage align="end" data-attr="posthog-ai-human-message-editor">
            <ChatMessageContent className="items-end">
                <div className="flex flex-col gap-2 w-fit min-w-64 max-w-4/5">
                    <div className="grid">
                        {/* The column takes the width of the bubble this editor replaced, so typing grows it downwards. */}
                        <div
                            aria-hidden
                            className="invisible col-start-1 row-start-1 h-0 overflow-hidden whitespace-pre-wrap break-words border px-2.5 text-sm"
                        >
                            {originalText ?? value}
                        </div>
                        <Textarea
                            value={value}
                            onChange={(event) => onChange(event.currentTarget.value)}
                            onKeyDown={(event) =>
                                handleMessageEditorKeyDown(event, {
                                    onSave: () => !saveDisabledReason && onSave(),
                                    onCancel: () => onCancel('escape'),
                                })
                            }
                            autoFocus
                            rows={3}
                            disabled={saving}
                            aria-label="Edit message"
                            className="col-start-1 row-start-1 w-0 min-w-full"
                        />
                    </div>
                    {noticeLoadingText ? (
                        <div className="w-0 min-w-full text-muted-foreground text-xs">{noticeLoadingText}</div>
                    ) : (
                        notice && <div className="w-0 min-w-full text-muted-foreground text-xs">{notice}</div>
                    )}
                    {error && <div className="w-0 min-w-full text-destructive-foreground text-xs">{error}</div>}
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
                </div>
            </ChatMessageContent>
        </ChatMessage>
    )
}
