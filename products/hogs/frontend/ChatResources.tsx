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

export function ChatResources({ hog, entries }: { hog: string; entries: ChatReference[] }): JSX.Element | null {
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
        <ul className="HogsChatResource" aria-label="Changes from this reply">
            {(expanded ? entries : entries.slice(0, 4)).map((entry, index) => {
                const Icon = (entry.section && icons[entry.section as keyof typeof icons]) || IconCheck
                const full = [entry.label, entry.fullText || entry.text].filter(Boolean).join(' · ')
                const content = (
                    <>
                        <Icon aria-hidden />
                        {entry.label && <span className="HogsChatResource__type">{entry.label}</span>}
                        <span className="HogsChatResource__text">{entry.text}</span>
                    </>
                )
                return (
                    <li key={index}>
                        {entry.section ? (
                            <LinkPrimitive to={hogUrl(hog, entry.section, entry.item)} aria-label={full} title={full}>
                                {content}
                            </LinkPrimitive>
                        ) : (
                            <span className="HogsChatResource__note" title={full}>
                                {content}
                            </span>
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
