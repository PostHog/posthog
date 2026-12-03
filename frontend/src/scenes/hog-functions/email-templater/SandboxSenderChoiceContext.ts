import { createContext } from 'react'

export interface SandboxSenderChoice {
    selected: boolean
    onlySender: boolean
    fromLine: string | null
    onSelect: () => void
    /** What the person does next to send from their own sender. A workflow step says to save and reload by default. */
    nextStepNote?: string
}

export const SandboxSenderChoiceContext = createContext<SandboxSenderChoice | null>(null)
