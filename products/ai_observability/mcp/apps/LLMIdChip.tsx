import { Check, Copy } from 'lucide-react'
import { type ReactElement, useState } from 'react'

import { Button } from '@posthog/quill'

export interface LLMIdChipProps {
    id: string
    /** What the id is, for the copy button's title, such as "trace ID". */
    description: string
}

export function LLMIdChip({ id, description }: LLMIdChipProps): ReactElement {
    const [copied, setCopied] = useState(false)
    return (
        <Button
            variant="outline"
            size="xs"
            className="max-w-full font-mono"
            title={`Copy ${description}`}
            onClick={() => {
                void navigator.clipboard?.writeText(id).then(() => {
                    setCopied(true)
                    setTimeout(() => setCopied(false), 1500)
                })
            }}
        >
            <span className="truncate">{id}</span>
            {copied ? <Check className="size-3 shrink-0" /> : <Copy className="size-3 shrink-0" />}
        </Button>
    )
}
