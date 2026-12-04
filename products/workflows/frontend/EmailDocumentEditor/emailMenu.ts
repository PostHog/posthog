import type { JSONContent } from '@tiptap/core'

export interface EmailMenuItem {
    text: string
    url: string
}

export type EmailMenuLayout = 'horizontal' | 'vertical'

export interface EmailMenuAttrs {
    items: EmailMenuItem[]
    layout: EmailMenuLayout
    separator: string
}

export const DEFAULT_MENU_PADDING_X = 12
export const DEFAULT_MENU_PADDING_Y = 6
export const MENU_SEPARATOR_MAX_LENGTH = 10

/** The block's settings with anything unexpected dropped, so a document from the API renders what the editor can show. */
export function safeMenuAttrs(attrs: Record<string, any> | undefined): EmailMenuAttrs {
    const items = Array.isArray(attrs?.items) ? attrs.items : []
    const layout = attrs?.layout === 'vertical' ? 'vertical' : 'horizontal'
    return {
        items: items
            .filter((item: unknown) => !!item && typeof item === 'object')
            .map((item: any) => ({ text: String(item.text ?? ''), url: String(item.url ?? '') })),
        layout,
        // Items under each other don't need anything between them, as in the old editor.
        separator:
            layout === 'vertical'
                ? ''
                : Array.from(String(attrs?.separator ?? ''))
                      .slice(0, MENU_SEPARATOR_MAX_LENGTH)
                      .join(''),
    }
}

export const STARTER_MENU: JSONContent = {
    type: 'emailMenu',
    attrs: {
        items: [
            { text: 'Home', url: '' },
            { text: 'Blog', url: '' },
            { text: 'Contact', url: '' },
        ],
        layout: 'horizontal',
        separator: '|',
        emailStyle: { textAlign: 'center' },
    },
}
