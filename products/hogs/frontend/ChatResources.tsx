import './chatResources.scss'

import { useState } from 'react'

import {
    IconCheck,
    IconDirectedGraph,
    IconLightBulb,
    IconListCheck,
    IconMessage,
    IconRewind,
    IconShield,
    IconTarget,
} from '@posthog/icons'
import { Button } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { ChatReference } from './chatReferences'
import { hogUrl } from './hogSections'

export function ChatResources({
    hog,
    entries,
    label = 'Changes from this reply',
}: {
    hog: string
    entries: ChatReference[]
    label?: string
}): JSX.Element | null {
    const [expanded, setExpanded] = useState(false)
    if (!entries.length) {
        return null
    }
    const icons = {
        mission: IconTarget,
        facts: IconLightBulb,
        rules: IconShield,
        tasks: IconListCheck,
        routines: IconRewind,
        sources: IconDirectedGraph,
        inbox: IconMessage,
    }
    return (
        <ul className="HogsChatResource" aria-label={label}>
            {(expanded ? entries : entries.slice(0, 4)).map((entry, index) => {
                const Icon = (entry.section && icons[entry.section as keyof typeof icons]) || IconCheck
                const full = [entry.label, entry.fullText || entry.text].filter(Boolean).join(' · ')
                const content = (
                    <>
                        <Icon aria-hidden />
                        <span className="HogsChatResource__text">
                            {entry.label && <span className="HogsChatResource__type">{entry.label}</span>}
                            {entry.label && ' '}
                            <span>{entry.text}</span>
                        </span>
                    </>
                )
                return (
                    <li key={index}>
                        {entry.section ? (
                            <LinkPrimitive to={hogUrl(hog, entry.section, entry.item)} aria-label={full}>
                                {content}
                            </LinkPrimitive>
                        ) : (
                            <span className="HogsChatResource__note">{content}</span>
                        )}
                    </li>
                )
            })}
            {entries.length > 4 && (
                <li>
                    <Button size="xs" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
                        {expanded ? 'Show fewer changes' : 'Show ' + (entries.length - 4) + ' more changes'}
                    </Button>
                </li>
            )}
        </ul>
    )
}
