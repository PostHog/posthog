import { LemonButton, LemonTextArea, Spinner } from '@posthog/lemon-ui'

import { handleMessageEditorKeyDown } from '../utils/messageEditorKeys'

export interface HumanMessageEditorProps {
    value: string
    onChange: (value: string) => void
    onSave: () => void
    onCancel: (source: 'button' | 'escape') => void
    saving: boolean
    error: string | null
    saveDisabledReason?: string
    /** What saving removes from the conversation, shown above the buttons. */
    notice?: string | null
    /** Shown while the notice is still being worked out. */
    noticeLoadingText?: string | null
    /** The message as its bubble showed it. The editor keeps that bubble's width. */
    originalText?: string
}

export function HumanMessageEditor({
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
        <div className="flex flex-col items-end w-full" data-attr="posthog-ai-human-message-editor">
            <div className="flex flex-col gap-2 w-fit min-w-64 max-w-4/5">
                <div className="grid">
                    {/* The column takes the width of the bubble this editor replaced, so typing grows it downwards. */}
                    <div
                        aria-hidden
                        className="invisible col-start-1 row-start-1 h-0 overflow-hidden whitespace-pre-wrap break-words border px-3 font-medium"
                    >
                        {originalText ?? value}
                    </div>
                    <LemonTextArea
                        className="col-start-1 row-start-1 w-0 min-w-full"
                        value={value}
                        onChange={onChange}
                        onKeyDown={(event) =>
                            handleMessageEditorKeyDown(event, {
                                onSave: () => !saveDisabledReason && onSave(),
                                onCancel: () => onCancel('escape'),
                            })
                        }
                        autoFocus
                        minRows={2}
                        maxRows={12}
                        disabled={saving}
                        aria-label="Edit message"
                    />
                </div>
                {noticeLoadingText ? (
                    <div className="flex items-center gap-1 w-0 min-w-full text-muted text-xs">
                        <Spinner textColored />
                        {noticeLoadingText}
                    </div>
                ) : (
                    notice && <div className="w-0 min-w-full text-muted text-xs">{notice}</div>
                )}
                {error && <div className="w-0 min-w-full text-danger text-xs">{error}</div>}
                <div className="flex flex-wrap justify-end gap-2">
                    <LemonButton
                        type="secondary"
                        size="small"
                        onClick={() => onCancel('button')}
                        disabledReason={saving ? 'Saving your edit' : undefined}
                        data-attr="posthog-ai-human-message-edit-cancel"
                    >
                        Cancel
                    </LemonButton>
                    <LemonButton
                        type="primary"
                        size="small"
                        onClick={onSave}
                        loading={saving}
                        disabledReason={saveDisabledReason}
                        data-attr="posthog-ai-human-message-edit-save"
                    >
                        Save
                    </LemonButton>
                </div>
            </div>
        </div>
    )
}
