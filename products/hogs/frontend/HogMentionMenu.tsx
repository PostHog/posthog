import { type RefObject, useEffect, useState } from 'react'

import { Button, MenuLabel } from '@posthog/quill'

import { COMPOSER_MENU_CLASS } from 'products/posthog_ai/frontend/api/composer'

import { HogPortrait } from './HogPortrait'

export interface HogMentionable {
    id: string
    name: string
    icon?: { hedgehog: string; color?: string } | null
}

export function HogMentionMenu({
    text,
    hogs,
    textAreaRef,
    onSelect,
}: {
    text: string
    hogs: HogMentionable[]
    textAreaRef: RefObject<HTMLTextAreaElement>
    onSelect: (text: string) => void
}): JSX.Element | null {
    const mention = /(^|\s)@([^@\n]*)$/.exec(text)
    const query = mention && !mention[2].endsWith(' ') ? mention[2].toLowerCase() : null
    const matches = query === null ? [] : hogs.filter((hog) => hog.name.toLowerCase().includes(query)).slice(0, 6)
    const [active, setActive] = useState(0)
    const [dismissedFor, setDismissedFor] = useState<string | null>(null)
    const visible = matches.length > 0 && dismissedFor !== text
    const activeIndex = Math.min(active, Math.max(matches.length - 1, 0))

    useEffect(() => setActive(0), [query])

    const select = (hog: HogMentionable | undefined): void => {
        if (!hog || !mention) {
            return
        }
        onSelect(`${text.slice(0, mention.index + mention[1].length)}@${hog.name} `)
        textAreaRef.current?.focus()
    }

    useEffect(() => {
        if (!visible) {
            return
        }
        const handleKeyDown = (event: KeyboardEvent): void => {
            if (event.target !== textAreaRef.current) {
                return
            }
            if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
                event.preventDefault()
                const step = event.key === 'ArrowDown' ? 1 : -1
                setActive((activeIndex + step + matches.length) % matches.length)
            } else if ((event.key === 'Enter' || event.key === 'Tab') && !event.shiftKey) {
                event.preventDefault()
                event.stopPropagation()
                select(matches[activeIndex])
            } else if (event.key === 'Escape') {
                event.preventDefault()
                event.stopPropagation()
                setDismissedFor(text)
            }
        }
        document.addEventListener('keydown', handleKeyDown, { capture: true })
        return () => document.removeEventListener('keydown', handleKeyDown, { capture: true })
    })

    if (!visible) {
        return null
    }
    return (
        <div
            data-quill
            className={`quill-menu__content absolute bottom-1.5 left-0 w-[min(320px,100%)] ${COMPOSER_MENU_CLASS}`}
        >
            <div className="quill-menu__scroller" role="listbox" aria-label="Mention a Hog">
                <MenuLabel>Hogs</MenuLabel>
                {matches.map((hog, index) => (
                    <Button
                        type="button"
                        role="option"
                        key={hog.id}
                        size="row"
                        left
                        aria-selected={index === activeIndex}
                        data-highlighted={index === activeIndex ? '' : undefined}
                        className="w-full"
                        onMouseDown={(event) => event.preventDefault()}
                        onMouseEnter={() => setActive(index)}
                        onClick={() => select(hog)}
                    >
                        <HogPortrait topic={hog} size={16} />
                        <span className="truncate">{hog.name}</span>
                    </Button>
                ))}
            </div>
        </div>
    )
}
