import { useValues } from 'kea'
import { Form } from 'kea-forms'
import { useId } from 'react'

import { LemonButton, LemonInput, LemonModal } from '@posthog/lemon-ui'

import { LemonField } from 'lib/lemon-ui/LemonField'

import {
    SourceMinOccurrencesModalLogicProps,
    sourceMinOccurrencesModalLogic,
} from '../../logics/sourceMinOccurrencesModalLogic'
import { SignalSourceConfig } from '../../types'

export interface SourceMinOccurrencesModalProps {
    sourceConfig: SignalSourceConfig
    sourceLabel: string
    onClose: () => void
}

export function SourceMinOccurrencesModal({
    sourceConfig,
    sourceLabel,
    onClose,
}: SourceMinOccurrencesModalProps): JSX.Element {
    const formId = useId()
    const logicProps: SourceMinOccurrencesModalLogicProps = { sourceConfig, onClose }
    const { isSourceMinOccurrencesSubmitting, sourceMinOccurrencesChanged } = useValues(
        sourceMinOccurrencesModalLogic(logicProps)
    )

    const handleClose = (): void => {
        if (!isSourceMinOccurrencesSubmitting) {
            onClose()
        }
    }

    return (
        <LemonModal
            isOpen
            onClose={handleClose}
            title={`Minimum occurrences for ${sourceLabel}`}
            description="Hold back issues until they happen often enough. Held issues are checked again on every sync and become signals once they reach the minimums you set. An issue held for 30 days, or resolved meanwhile, is dropped."
            width={480}
            hasUnsavedInput={sourceMinOccurrencesChanged}
            footer={
                <>
                    <LemonButton
                        type="secondary"
                        onClick={handleClose}
                        disabledReason={isSourceMinOccurrencesSubmitting ? 'Saving' : undefined}
                    >
                        Cancel
                    </LemonButton>
                    <LemonButton
                        type="primary"
                        form={formId}
                        htmlType="submit"
                        loading={isSourceMinOccurrencesSubmitting}
                        data-attr="signal-source-min-occurrences-save"
                    >
                        Save
                    </LemonButton>
                </>
            }
        >
            <Form
                logic={sourceMinOccurrencesModalLogic}
                props={logicProps}
                formKey="sourceMinOccurrences"
                id={formId}
                enableFormOnSubmit
            >
                <div className="flex flex-col gap-3">
                    <LemonField name="minEventCount" label="Minimum events" help="Leave empty for no minimum.">
                        {({ value, onChange }) => (
                            <LemonInput
                                type="number"
                                min={1}
                                step={1}
                                placeholder="No minimum"
                                value={value ?? undefined}
                                onChange={(newValue) => onChange(newValue ?? null)}
                                disabled={isSourceMinOccurrencesSubmitting}
                                data-attr="signal-source-min-event-count"
                            />
                        )}
                    </LemonField>
                    <LemonField name="minUserCount" label="Minimum affected users" help="Leave empty for no minimum.">
                        {({ value, onChange }) => (
                            <LemonInput
                                type="number"
                                min={1}
                                step={1}
                                placeholder="No minimum"
                                value={value ?? undefined}
                                onChange={(newValue) => onChange(newValue ?? null)}
                                disabled={isSourceMinOccurrencesSubmitting}
                                data-attr="signal-source-min-user-count"
                            />
                        )}
                    </LemonField>
                </div>
            </Form>
        </LemonModal>
    )
}
