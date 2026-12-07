import { ReactNode, useId, useLayoutEffect, useRef, useState } from 'react'

import { IconEllipsis } from '@posthog/icons'
import { Button, Popover, PopoverContent, PopoverTrigger } from '@posthog/quill'

export interface QuillSceneTitleActionsProps {
    /** The product settings gear. A folded row drops it, because the Help menu links the same page. */
    settings?: ReactNode
    /** The page and product actions, with the page primary last. */
    children?: ReactNode
}

/**
 * The right side of the consistent scene header's first row. When the header folds its actions (`data-fold-actions`,
 * set by `useSceneHeaderFit`), the page primary stays, and the actions before it move into a ⋯ menu beside it.
 *
 * Custom: the actions arrive as one rendered node, so the split is done with CSS rules on their order rather than by
 * counting props. Quill's buttons set `display` with important utilities in the `utilities` layer, and important rules
 * in an earlier layer win, so the rules sit in `base`.
 */
export function QuillSceneTitleActions({ settings, children }: QuillSceneTitleActionsProps): JSX.Element {
    const scope = useId()
    const row = useRef<HTMLDivElement | null>(null)
    const [count, setCount] = useState(0)

    useLayoutEffect(() => {
        setCount(row.current?.children.length ?? 0)
    }, [children])

    const rules = [
        '@layer base {',
        `[data-fold-actions] [data-title-actions="${scope}"] > :not(:last-child) { display: none !important; }`,
        `[data-title-overflow="${scope}"] > :last-child { display: none !important; }`,
        '}',
    ].join('\n')

    return (
        <>
            <style>{rules}</style>
            {settings && <span className="contents in-data-fold-actions:hidden">{settings}</span>}
            {count > 1 && (
                <span className="hidden in-data-fold-actions:flex">
                    <Popover>
                        <PopoverTrigger
                            render={
                                <Button
                                    variant="default"
                                    size="icon"
                                    aria-label="More page actions"
                                    data-attr="scene-title-more-actions"
                                />
                            }
                        >
                            <IconEllipsis />
                        </PopoverTrigger>
                        <PopoverContent align="end" className="w-auto p-1">
                            <div
                                data-title-overflow={scope}
                                className="flex flex-col items-stretch gap-1 [&>*]:w-full [&>*]:justify-start"
                            >
                                {children}
                            </div>
                        </PopoverContent>
                    </Popover>
                </span>
            )}
            <div ref={row} data-title-actions={scope} className="flex items-center gap-1">
                {children}
            </div>
        </>
    )
}
