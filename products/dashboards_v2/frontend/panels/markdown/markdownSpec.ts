import { z } from 'zod'

import { lazyWithRetry } from 'lib/utils/retryImport'

import { definePanel } from '../core/panelDefinition'
import type { PanelSize, PanelSpec } from '../core/panelSpec'

export const markdownConfigSchema = z.strictObject({ text: z.string() })

export type MarkdownConfig = z.infer<typeof markdownConfigSchema>

// Three rows (54px) fit one line of text or one large heading inside the card's padding.
const TEXT_SIZE = { w: 8, h: 8, minW: 4, minH: 3 }

/** A text tile's size. A title and its gap (32px) need a fourth row (76px), so the body keeps its one line. */
export function markdownSize(panel: { title?: string }): PanelSize {
    return panel.title ? { ...TEXT_SIZE, minH: 4 } : TEXT_SIZE
}

export const markdownSpec: PanelSpec<MarkdownConfig, 'markdown'> = {
    type: 'markdown',
    size: TEXT_SIZE,
    sizeFor: markdownSize,
    configSchema: markdownConfigSchema,
    allowedCustomizations: ['backgroundColor'],
}

// The editor pulls in the rich text stack, which a dashboard with no text tile shouldn't download.
const MarkdownPanel = lazyWithRetry(() =>
    import('./MarkdownPanel').then((module) => ({ default: module.MarkdownPanel }))
)

export const markdownPanel = definePanel({
    ...markdownSpec,
    addTileOptions: [
        {
            label: 'Text',
            create: () => ({
                type: 'markdown',
                config: { text: '' },
                appearance: { backgroundColor: 'transparent', border: false },
            }),
        },
    ],
    Component: MarkdownPanel,
})
