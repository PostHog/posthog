import { useEffect, useState } from 'react'

import { Input } from '@posthog/quill'

import { brandNameToSave } from './brandCatalog'

export interface AiVisibilityBrandNameInputProps {
    name: string
    domain: string
    disabledReason?: string
    onRename: (name: string) => void
}

/** A brand's name, editable in place. It saves when the field loses focus or on Enter, and Escape undoes the edit. */
export const AiVisibilityBrandNameInput = ({
    name,
    domain,
    disabledReason,
    onRename,
}: AiVisibilityBrandNameInputProps): JSX.Element => {
    const [draft, setDraft] = useState(name)
    // A finished save shows the stored name, including the old one when the API refused the rename.
    useEffect(() => {
        if (!disabledReason) {
            setDraft(name)
        }
    }, [name, disabledReason])

    const commit = (): void => {
        if (disabledReason) {
            return
        }
        const next = brandNameToSave(name, draft)
        if (next) {
            onRename(next)
        } else {
            setDraft(name)
        }
    }

    return (
        <Input
            size="sm"
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            onBlur={commit}
            onKeyDown={(event) => {
                if (event.key === 'Enter') {
                    event.currentTarget.blur()
                } else if (event.key === 'Escape') {
                    setDraft(name)
                }
            }}
            aria-label={`Name of ${domain}`}
            disabledReason={disabledReason}
            className="w-48 max-w-full font-semibold"
            data-attr="ai-visibility-brand-name"
        />
    )
}
