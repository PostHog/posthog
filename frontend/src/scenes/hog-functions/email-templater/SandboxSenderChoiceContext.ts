import { createContext } from 'react'

export interface SandboxSenderChoice {
    selected: boolean
    onlySender: boolean
    fromLine: string | null
    onSelect: () => void
    nextStepNote?: string
}

export const SandboxSenderChoiceContext = createContext<SandboxSenderChoice | null>(null)
