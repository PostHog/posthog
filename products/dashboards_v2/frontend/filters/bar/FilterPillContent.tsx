import './FilterPillContent.css'

import type { ReactNode } from 'react'

import { IconChevronDown } from '@posthog/icons'

import { INCOMPLETE_LABEL } from '../filterDefinition'

export function FilterPillContent({ label, summary }: { label: string; summary?: ReactNode }): JSX.Element {
    return (
        <>
            <span className="FilterPillContent__label">{label}</span>
            {summary ?? <span className="FilterPillContent__incomplete">{INCOMPLETE_LABEL}</span>}
            <IconChevronDown />
        </>
    )
}
