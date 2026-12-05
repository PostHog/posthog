import { useValues } from 'kea'
import { type RefObject, useEffect, useRef, useState } from 'react'

import { Button, MenuLabel } from '@posthog/quill'

import { COMPOSER_MENU_CLASS } from 'products/posthog_ai/frontend/api/composer'

import { HogPortrait } from './HogPortrait'
import { hogsLogic } from './hogsLogic'

export function HogMentionMenu({
    text,
    project,
    hog,
    textAreaRef,
    onSelect,
}: {
    text: string
    project: number
    hog: string
    textAreaRef: RefObject<HTMLTextAreaElement>
    onSelect: (text: string) => void
}): JSX.Element | null {
    const { hogs } = useValues(hogsLogic({ project }))
    const mention = /(^|\s)@([^@\n]*)$/.exec(text)
    const query = mention && !mention[2].endsWith(' ') ? mention[2].toLowerCase() : null
    const matches =
        query === null || !hogs
            ? []
            : Object.values(hogs)
                  .map((snapshot) => snapshot.state.topic)
                  .filter((topic) => topic.id !== hog && topic.name.toLowerCase().includes(query))
                  .slice(0, 6)
    const [active, setActive] = useState(0)
    const [dismissedFor, setDismissedFor] = useState<string | null>(null)
    const inserted = useRef<string | null>(null)
    const visible = matches.length > 0 && dismissedFor !== text
    const activeIndex = Math.min(active, Math.max(matches.length - 1, 0))

    useEffect(() => setActive(0), [query])

    const select = (name: string): void => {
        if (!mention) {
            return
        }
        const next = `${text.slice(0, mention.index + mention[1].length)}@${name} `
        inserted.current = next
        onSelect(next)
        textAreaRef.current?.focus()
    }

    useEffect(() => {
        const textarea = textAreaRef.current
        if (!textarea || inserted.current === null) {
            return
        }
        const handleKeyDown = (event: KeyboardEvent): void => {
            const atInsertedEnd =
                textarea.value === inserted.current && textarea.selectionStart === textarea.value.length
            inserted.current = null
            if (event.key === ' ' && atInsertedEnd) {
                event.preventDefault()
            }
        }
        textarea.addEventListener('keydown', handleKeyDown, { once: true })
        return () => textarea.removeEventListener('keydown', handleKeyDown)
    }, [text, textAreaRef])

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
                select(matches[activeIndex].name)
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
                <MenuLabel className="normal-case tracking-normal">Hogs</MenuLabel>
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
                        onClick={() => select(hog.name)}
                    >
                        <HogPortrait topic={hog} size={16} />
                        <span className="truncate">{hog.name}</span>
                    </Button>
                ))}
            </div>
        </div>
    )
}
