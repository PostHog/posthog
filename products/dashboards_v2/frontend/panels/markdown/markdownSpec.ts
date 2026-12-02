import { z } from 'zod'

import { lazyWithRetry } from 'lib/utils/retryImport'

import { definePanel } from '../core/panelDefinition'
import type { PanelSpec } from '../core/panelSpec'

export const markdownConfigSchema = z.strictObject({ text: z.string() })

export type MarkdownConfig = z.infer<typeof markdownConfigSchema>

export const markdownSpec: PanelSpec<MarkdownConfig, 'markdown'> = {
    type: 'markdown',
    // Five rows fit a heading and two lines of text, so a shrunk card still shows some of its body.
    size: { w: 8, h: 8, minW: 4, minH: 5 },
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
