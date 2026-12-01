import { Extension } from '@tiptap/core'
import { NodeSelection, Plugin, PluginKey, Selection, TextSelection } from '@tiptap/pm/state'
import { Decoration, DecorationSet } from '@tiptap/pm/view'

import { blockAtPos, moveBlock } from './emailCommands'
import { safeEmailVisibility } from './renderEmailHtml'

const LIQUID_TAG = /\{%[\s\S]*?%\}/g

export const EmailLiquidHighlight = Extension.create({
    name: 'emailLiquidHighlight',
    addProseMirrorPlugins() {
        return [
            new Plugin({
                key: new PluginKey('emailLiquidHighlight'),
                props: {
                    decorations: (state) => {
                        const decorations: Decoration[] = []
                        state.doc.descendants((node, pos) => {
                            if (!node.isText || !node.text) {
                                return
                            }
                            for (const match of node.text.matchAll(LIQUID_TAG)) {
                                decorations.push(
                                    Decoration.inline(pos + match.index, pos + match.index + match[0].length, {
                                        class: 'email-canvas-liquid-tag',
                                    })
                                )
                            }
                        })
                        return DecorationSet.create(state.doc, decorations)
                    },
                },
            }),
        ]
    },
})

export function visibilityLabel(raw: unknown): string {
    const visibility = safeEmailVisibility(raw)
    if (!visibility) {
        return ''
    }
    return [
        visibility.condition &&
            `Only if ${visibility.condition.label || visibility.condition.before.replace(/^\{%-?\s*(if|unless)\s*|\s*-?%\}$/g, '')}`,
        visibility.hideDesktop && 'Hidden on desktop',
        visibility.hideMobile && 'Hidden on phones',
    ]
        .filter(Boolean)
        .join(' · ')
}

export const EmailVisibilityBadges = Extension.create({
    name: 'emailVisibilityBadges',
    addProseMirrorPlugins() {
        return [
            new Plugin({
                key: new PluginKey('emailVisibilityBadges'),
                props: {
                    decorations: (state) => {
                        const decorations: Decoration[] = []
                        state.doc.descendants((node, pos) => {
                            const label = visibilityLabel(node.attrs.emailVisibility)
                            if (label) {
                                decorations.push(
                                    Decoration.node(pos, pos + node.nodeSize, {
                                        class: 'email-canvas-conditional',
                                        'data-visibility-label': label,
                                    })
                                )
                            }
                        })
                        return DecorationSet.create(state.doc, decorations)
                    },
                },
            }),
        ]
    },
})

const KEPT_WHEN_TYPED_OVER = ['emailHtml', 'emailSection', 'emailColumns']

function isBlockOfContentSelected(selection: Selection): boolean {
    return selection instanceof NodeSelection && KEPT_WHEN_TYPED_OVER.includes(selection.node.type.name)
}

export const EmailBlockKeymap = Extension.create({
    name: 'emailBlockKeymap',
    addKeyboardShortcuts() {
        const move = (direction: -1 | 1) => () => {
            const block = blockAtPos(this.editor.state.doc, this.editor.state.selection.from)
            return block ? moveBlock(this.editor, block, direction) : false
        }
        let firstPress: Selection | null = null
        const keepsSelection = (selection: Selection): boolean => {
            const isSecondPress = firstPress === selection
            firstPress = isSecondPress ? null : selection
            return !isSecondPress
        }
        const selectBlockText = (): boolean => {
            const { selection, tr } = this.editor.state
            const { $from, $to } = selection
            if (selection instanceof NodeSelection && selection.node.isBlock) {
                return keepsSelection(selection)
            }
            if (!$from.parent.isTextblock || !$from.sameParent($to)) {
                return false
            }
            const start = $from.start()
            const end = $from.end()
            if (start === end) {
                return keepsSelection(selection)
            }
            firstPress = null
            if (selection.from === start && selection.to === end) {
                return false
            }
            this.editor.view.dispatch(tr.setSelection(TextSelection.create(tr.doc, start, end)))
            return true
        }
        return { 'Alt-ArrowUp': move(-1), 'Alt-ArrowDown': move(1), 'Mod-a': selectBlockText }
    },
    addProseMirrorPlugins() {
        return [
            new Plugin({
                key: new PluginKey('emailClickOutOfNode'),
                props: {
                    handleTextInput: (view) => isBlockOfContentSelected(view.state.selection),
                    handleClick: (view, pos, event) => {
                        const { selection, doc } = view.state
                        if (!(selection instanceof NodeSelection) || (pos >= selection.from && pos <= selection.to)) {
                            return false
                        }
                        const clicked = view.posAtCoords({ left: event.clientX, top: event.clientY })
                        if (clicked && clicked.inside >= 0 && doc.nodeAt(clicked.inside)?.isAtom) {
                            return false
                        }
                        view.dispatch(view.state.tr.setSelection(Selection.near(doc.resolve(pos))))
                        return true
                    },
                },
            }),
        ]
    },
})
