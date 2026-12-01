import { useRef, useState } from 'react'

import { LemonButton } from '@posthog/lemon-ui'

import type { NotebookVariableValue } from 'scenes/notebooks/Notebook/notebookVariables'

import { acceptsNotebookInputValue } from '../notebookInputValue'
import { WidgetArtifactFrame, type WidgetArtifactFrameProps } from './WidgetArtifactFrame'

type ProposedInput = {
    name: string
    value: NotebookVariableValue
    apply: () => void
    dismiss: () => void
}

export function NotebookWidgetInputFrame(props: WidgetArtifactFrameProps): JSX.Element {
    const [proposal, setProposal] = useState<ProposedInput | null>(null)
    const current = useRef<ProposedInput | null>(null)
    const [savingName, setSavingName] = useState<string | null>(null)
    const latest = useRef(props)
    latest.current = props

    const propose: NonNullable<WidgetArtifactFrameProps['onConfirmInput']> = async (name, value, signal) => {
        const input = latest.current.inputs?.find((item) => item.name === name)
        if (!input || !acceptsNotebookInputValue(input.type, value)) {
            throw new Error('This widget cannot change that notebook variable to this value.')
        }
        if (current.current) {
            throw new Error('Review the pending notebook change first.')
        }
        if (signal.aborted) {
            throw new Error('This notebook change expired.')
        }
        let pending!: ProposedInput
        const decision = new Promise<void>((resolve, reject) => {
            pending = {
                name,
                value,
                apply: resolve,
                dismiss: () => reject(new Error('The notebook variable change was dismissed.')),
            }
        })
        current.current = pending
        setProposal(pending)
        signal.addEventListener('abort', pending.dismiss, { once: true })
        try {
            await decision
            if (signal.aborted) {
                throw new Error('This notebook change expired.')
            }
            setProposal(null)
        } catch (error) {
            current.current = null
            setProposal(null)
            throw error
        } finally {
            signal.removeEventListener('abort', pending.dismiss)
        }
    }

    const save: NonNullable<WidgetArtifactFrameProps['onSetInput']> = async (name, value, signal) => {
        setSavingName(name)
        try {
            const setInput = latest.current.onSetInput
            if (!setInput) {
                throw new Error('This widget can no longer change notebook variables.')
            }
            await setInput(name, value, signal)
        } finally {
            current.current = null
            setSavingName(null)
        }
    }

    return (
        <>
            <WidgetArtifactFrame
                {...props}
                onConfirmInput={props.onSetInput ? propose : undefined}
                onSetInput={props.onSetInput ? save : undefined}
            />
            {savingName && (
                <div role="status" className="absolute bottom-2 right-2 rounded border bg-primary p-2">
                    Saving {savingName}…
                </div>
            )}
            {proposal && (
                <div
                    className="absolute inset-x-2 bottom-2 z-10 rounded border bg-primary p-3 shadow ph-no-capture"
                    role="group"
                    aria-label="Proposed notebook change"
                >
                    <strong>Change {proposal.name} for everyone with notebook access?</strong>
                    <pre className="my-2 max-h-24 overflow-auto whitespace-pre-wrap break-all">
                        {JSON.stringify(proposal.value)}
                    </pre>
                    <div className="flex gap-2">
                        <LemonButton
                            type="primary"
                            size="small"
                            onMouseDown={(event) => event.preventDefault()}
                            onClick={proposal.apply}
                        >
                            Apply to notebook
                        </LemonButton>
                        <LemonButton
                            size="small"
                            onMouseDown={(event) => event.preventDefault()}
                            onClick={proposal.dismiss}
                        >
                            Dismiss
                        </LemonButton>
                    </div>
                </div>
            )}
        </>
    )
}
