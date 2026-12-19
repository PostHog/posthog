import { Field as KeaField, Form } from 'kea-forms'
import { ReactNode } from 'react'

import { Button, Field, FieldError } from '@posthog/quill'

import { PlayerCommentOverlayLogicProps, playerCommentOverlayLogic } from '../commenting/playerFrameCommentOverlayLogic'

export function QuillPlayerCommentForm({
    formProps,
    timeInRecording,
    editor,
    isEditing,
    submitting,
    onCancel,
    onSave,
}: {
    formProps: PlayerCommentOverlayLogicProps
    timeInRecording?: string | null
    editor: ReactNode
    isEditing: boolean
    submitting: boolean
    onCancel: () => void
    onSave: (asTask: boolean) => void
}): JSX.Element {
    return (
        <div data-quill className="absolute bottom-4 left-4 z-20 w-90">
            <div className="rounded-lg border border-border bg-card p-2 text-foreground shadow-lg">
                <Form
                    logic={playerCommentOverlayLogic}
                    props={formProps}
                    formKey="recordingComment"
                    id="recording-comment-form"
                    enableFormOnSubmit
                    className="flex flex-col gap-2"
                >
                    <div className="text-right text-xs text-muted-foreground">
                        <span>Comment at&nbsp;</span>
                        <span translate="no" className="font-mono text-foreground">
                            {timeInRecording}
                        </span>
                    </div>
                    <KeaField name="content" noStyle>
                        {({ error }) => (
                            <Field data-invalid={error ? true : undefined}>
                                <div data-not-quill>{editor}</div>
                                {error && <FieldError>{error}</FieldError>}
                            </Field>
                        )}
                    </KeaField>
                    <div className="flex justify-between gap-2">
                        <Button variant="outline" data-attr="cancel-recording-comment" onClick={onCancel}>
                            Cancel
                        </Button>
                        <div className="flex gap-2">
                            {!isEditing && (
                                <Button
                                    variant="outline"
                                    loading={submitting}
                                    data-attr="create-recording-comment-task-submit"
                                    onClick={() => onSave(true)}
                                >
                                    Add as task
                                </Button>
                            )}
                            <Button
                                variant="primary"
                                form="recording-comment-form"
                                loading={submitting}
                                data-attr="create-recording-comment-submit"
                                onClick={() => onSave(false)}
                            >
                                {isEditing ? 'Update' : 'Save'}
                            </Button>
                        </div>
                    </div>
                </Form>
            </div>
        </div>
    )
}
