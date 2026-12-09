import { isMermaidCodeBlock, isTextBlockNode, serializeNotebookNodes } from './documentModel'
import {
    FloatingToolbarCodeRange,
    FloatingToolbarListItemRange,
    FloatingToolbarTextRange,
    InlineLinkPasteResult,
    NOTEBOOK_EDITABLE_BLOCK_SELECTOR,
    RestoreSelectionRequest,
    RestoreTextRange,
} from './editorTypes'
import { applyLinkMarkToInlineNodes, splitInlineNodesAt } from './inlineContent'
import { getListItemRefKey } from './listModel'
import { sanitizeNotebookLinkHref } from './markdown'
import {
    NotebookBlockNode,
    NotebookComponentBlockNode,
    NotebookInlineNode,
    NotebookListBlockNode,
    NotebookTextBlockNode,
    NotebookTextSelectionRange,
} from './types'
import { getInlineText, normalizeInlineNodes } from './utils'

const TABLE_CELL_SELECTOR = '[data-markdown-notebook-table-section]'

export function getNotebookBlockElement(rootElement: HTMLElement | null, nodeId: string): HTMLElement | null {
    return (
        rootElement?.querySelector<HTMLElement>(
            `[data-markdown-notebook-node-id="${escapeAttributeSelectorValue(nodeId)}"]`
        ) ?? null
    )
}

export function escapeAttributeSelectorValue(value: string): string {
    return value.replace(/\\/g, '\\\\').replace(/"/g, '\\"')
}

export function getElementLineHeight(element: HTMLElement): number {
    const styles = window.getComputedStyle(element)
    const lineHeight = Number.parseFloat(styles.lineHeight)
    if (Number.isFinite(lineHeight)) {
        return lineHeight
    }

    const fontSize = Number.parseFloat(styles.fontSize)
    return Number.isFinite(fontSize) ? fontSize * 1.55 : 24
}

function getInlineDOMTextLength(node: Node): number {
    if (node.nodeType === Node.TEXT_NODE) {
        return node.textContent?.length ?? 0
    }
    if (node instanceof HTMLBRElement) {
        return 1
    }
    return Array.from(node.childNodes).reduce((length, child) => length + getInlineDOMTextLength(child), 0)
}

export function getSelectionRange(element: HTMLElement, nodeId: string): NotebookTextSelectionRange | null {
    const selection = window.getSelection()
    if (!selection || selection.rangeCount === 0) {
        return null
    }

    const range = selection.getRangeAt(0)
    if (!element.contains(range.commonAncestorContainer) && !rangeIntersectsNode(range, element)) {
        return null
    }
    const textLength = getInlineDOMTextLength(element)

    return {
        nodeId,
        start: element.contains(range.startContainer)
            ? getTextOffset(element, range.startContainer, range.startOffset)
            : 0,
        end: element.contains(range.endContainer)
            ? getTextOffset(element, range.endContainer, range.endOffset)
            : textLength,
    }
}

export function getNormalizedSelectionBounds(
    node: NotebookTextBlockNode,
    element: HTMLElement
): { start: number; end: number; textLength: number } {
    const textLength = getInlineText(node.children).length
    const range = getSelectionRange(element, node.id)
    if (!range) {
        return { start: 0, end: textLength, textLength }
    }

    const start = Math.max(0, Math.min(Math.min(range.start, range.end), textLength))
    const end = Math.max(start, Math.min(Math.max(range.start, range.end), textLength))
    return { start, end, textLength }
}

export function getSelectionClientRect(range: Range): DOMRect | null {
    if (typeof range.getBoundingClientRect !== 'function') {
        return null
    }

    const rect = range.getBoundingClientRect()
    if (rect.width || rect.height) {
        return rect
    }

    return typeof range.getClientRects === 'function' ? (range.getClientRects()[0] ?? null) : null
}

export function isCaretOnEdgeLine(element: HTMLElement, caret: Range, edge: 'first' | 'last'): boolean {
    const edgeRange = document.createRange()
    edgeRange.selectNodeContents(element)
    edgeRange.collapse(edge === 'first')
    const caretRect = getSelectionClientRect(caret)
    const edgeRect = getSelectionClientRect(edgeRange)
    if (!caretRect || !edgeRect) {
        return true
    }
    return Math.abs(caretRect.top - edgeRect.top) < getElementLineHeight(element) / 2
}

export function getCollapsedSelectionRange(element: HTMLElement, nodeId: string): NotebookTextSelectionRange | null {
    const range = getSelectionRange(element, nodeId)
    if (!range) {
        return null
    }
    return { nodeId, start: range.end, end: range.end }
}

export function getTextOffset(root: HTMLElement, container: Node, offset: number): number {
    // Range.toString() omits <br>, but each break occupies one character in the inline model.
    let textOffset =
        container.nodeType === Node.TEXT_NODE
            ? offset
            : Array.from(container.childNodes)
                  .slice(0, offset)
                  .reduce((length, child) => length + getInlineDOMTextLength(child), 0)

    let current: Node | null = container
    while (current && current !== root) {
        let sibling = current.previousSibling
        while (sibling) {
            textOffset += getInlineDOMTextLength(sibling)
            sibling = sibling.previousSibling
        }
        current = current.parentNode
    }
    return textOffset
}

export function restoreSelection(element: HTMLElement, start: number, end: number): void {
    if (element instanceof HTMLTextAreaElement || element instanceof HTMLInputElement) {
        element.focus()
        element.setSelectionRange(start, end)
        return
    }

    const selection = window.getSelection()
    if (!selection) {
        return
    }

    const range = document.createRange()
    const startPosition = findTextPosition(element, start)
    const endPosition = findTextPosition(element, end)
    range.setStart(startPosition.node, startPosition.offset)
    range.setEnd(endPosition.node, endPosition.offset)
    selection.removeAllRanges()
    selection.addRange(range)
}

export function scrollNotebookElementIntoView(element: HTMLElement): void {
    if (typeof element.scrollIntoView !== 'function') {
        return
    }

    element.scrollIntoView({ block: 'nearest', inline: 'nearest' })
}

function scrollNotebookRangeWithinElement(range: Range, element: HTMLElement, ownerWindow: Window): void {
    const rect = getSelectionClientRect(range)
    if (!rect) {
        return
    }

    const ownerDocument = element.ownerDocument
    const isViewport = element === (ownerDocument.scrollingElement ?? ownerDocument.documentElement)
    const style = ownerWindow.getComputedStyle(element)
    const elementBounds = element.getBoundingClientRect()
    const bounds = isViewport
        ? new DOMRect(0, 0, ownerWindow.innerWidth, ownerWindow.innerHeight)
        : new DOMRect(
              elementBounds.left + element.clientLeft,
              elementBounds.top + element.clientTop,
              element.clientWidth,
              element.clientHeight
          )

    if (isViewport || /auto|scroll/.test(style.overflowY)) {
        element.scrollTop += Math.min(0, rect.top - bounds.top) || Math.max(0, rect.bottom - bounds.bottom)
    }
    if (isViewport || /auto|scroll/.test(style.overflowX)) {
        element.scrollLeft += Math.min(0, rect.left - bounds.left) || Math.max(0, rect.right - bounds.right)
    }
}

export function scrollNotebookSelectionIntoView(element: HTMLElement): void {
    const selection = element.ownerDocument.getSelection()
    const range = selection?.rangeCount ? selection.getRangeAt(0) : null
    if (!range || !element.contains(range.startContainer) || !getSelectionClientRect(range)) {
        scrollNotebookElementIntoView(element)
        return
    }

    const ownerWindow = element.ownerDocument.defaultView
    if (!ownerWindow) {
        return
    }

    for (let parent: HTMLElement | null = element; parent; parent = parent.parentElement) {
        scrollNotebookRangeWithinElement(range, parent, ownerWindow)
    }
}

export function setNotebookSelectionStart(range: Range, node: NotebookBlockNode, element: HTMLElement): void {
    if (isTextBlockNode(node)) {
        const startPosition = findTextPosition(element, 0)
        range.setStart(startPosition.node, startPosition.offset)
        return
    }

    range.setStartBefore(element)
}

export function setNotebookSelectionEnd(range: Range, node: NotebookBlockNode, element: HTMLElement): void {
    if (isTextBlockNode(node)) {
        const endPosition = findTextPosition(element, getInlineText(node.children).length)
        range.setEnd(endPosition.node, endPosition.offset)
        return
    }

    range.setEndAfter(element)
}

export function restoreTextSelectionRanges(
    ranges: RestoreTextRange[],
    blockRefs: Record<string, HTMLElement | null>,
    listItemRefs: Record<string, HTMLElement | null> = {}
): void {
    const firstRange = ranges[0]
    const lastRange = ranges[ranges.length - 1]
    if (!firstRange || !lastRange) {
        return
    }

    const resolveElement = (range: RestoreTextRange): HTMLElement | null =>
        range.listItemIndex === undefined
            ? (blockRefs[range.nodeId] ?? null)
            : (listItemRefs[getListItemRefKey(range.nodeId, range.listItemIndex)] ?? null)
    const firstElement = resolveElement(firstRange)
    const lastElement = resolveElement(lastRange)
    const selection = window.getSelection()
    if (!firstElement || !lastElement || !selection) {
        return
    }

    const range = document.createRange()
    const startPosition = findTextPosition(firstElement, Math.min(firstRange.start, firstRange.end))
    const endPosition = findTextPosition(lastElement, Math.max(lastRange.start, lastRange.end))
    range.setStart(startPosition.node, startPosition.offset)
    range.setEnd(endPosition.node, endPosition.offset)
    selection.removeAllRanges()
    selection.addRange(range)
}

export function getElementForNode(node: Node): Element | null {
    return node instanceof Element ? node : node.parentElement
}

export function getClosestEditableBlockElement(element: Element | null): HTMLElement | null {
    const editableElement = element?.closest(NOTEBOOK_EDITABLE_BLOCK_SELECTOR)
    return editableElement instanceof HTMLElement ? editableElement : null
}

export function getSelectedInlineEditableElementOfType(
    notebookElement: HTMLElement | null,
    className: string
): HTMLElement | null {
    if (!notebookElement) {
        return null
    }

    const element = getInlineEditableElementForSelection(window.getSelection(), notebookElement)
    return element?.classList.contains(className) ? element : null
}

export function getInlineEditableElementForSelection(
    selection: Selection | null,
    rootElement: HTMLElement
): HTMLElement | null {
    if (!selection?.anchorNode || !rootElement.contains(selection.anchorNode)) {
        return null
    }

    return getClosestEditableBlockElement(getElementForNode(selection.anchorNode))
}

/** The subset of Range that StaticRange (from InputEvent.getTargetRanges) also implements. */
type EditTargetRange = Pick<Range, 'collapsed' | 'startContainer' | 'endContainer'>

/**
 * Whether a native input event would edit content across inline-editable element boundaries.
 * The browser implements such edits by restructuring the DOM in place (merging two `<li>`
 * elements, joining table cells), which desyncs the React-managed element tree and makes the
 * next React commit throw removeChild/insertBefore DOM exceptions — so these browser defaults
 * must never be allowed to run.
 */
export function inputEventCrossesInlineEditableBoundary(event: InputEvent, rootElement: HTMLElement): boolean {
    const eventWithTargetRanges = event as InputEvent & { getTargetRanges?: () => EditTargetRange[] }
    const targetRanges =
        typeof eventWithTargetRanges.getTargetRanges === 'function' ? eventWithTargetRanges.getTargetRanges() : []
    if (targetRanges.length) {
        return targetRanges.some((targetRange) => rangeCrossesInlineEditableBoundary(targetRange, rootElement))
    }

    const selection = window.getSelection()
    if (!selection || selection.rangeCount === 0 || selection.isCollapsed) {
        return false
    }

    return rangeCrossesInlineEditableBoundary(selection.getRangeAt(0), rootElement)
}

function rangeCrossesInlineEditableBoundary(range: EditTargetRange, rootElement: HTMLElement): boolean {
    if (range.collapsed || !rootElement.contains(range.startContainer) || !rootElement.contains(range.endContainer)) {
        return false
    }

    const startElement = getClosestEditableBlockElement(getElementForNode(range.startContainer))
    const endElement = getClosestEditableBlockElement(getElementForNode(range.endContainer))
    return !startElement || !endElement || startElement !== endElement
}

export function getCollapsedSelectionRestoreRequest(
    selection: Selection | null,
    rootElement: HTMLElement
): RestoreSelectionRequest | null {
    if (!selection || !selection.isCollapsed) {
        return null
    }

    const element = getInlineEditableElementForSelection(selection, rootElement)
    const nodeId = element?.dataset.markdownNotebookNodeId
    if (!element || !nodeId) {
        return null
    }

    const range = getSelectionRange(element, nodeId)
    if (!range) {
        return null
    }

    const offset = range.end
    const listItemIndex = element.dataset.markdownNotebookListItemIndex
    if (listItemIndex !== undefined) {
        return {
            nodeId,
            listItemIndex: Number(listItemIndex),
            listItemId: element.dataset.markdownNotebookListItemId,
            start: offset,
            end: offset,
        }
    }

    const tableSection = element.dataset.markdownNotebookTableSection
    const tableRowIndex = element.dataset.markdownNotebookTableRowIndex
    const tableColumnIndex = element.dataset.markdownNotebookTableColumnIndex
    if (
        (tableSection === 'header' || tableSection === 'body') &&
        tableRowIndex !== undefined &&
        tableColumnIndex !== undefined
    ) {
        return {
            nodeId,
            tableCell: {
                section: tableSection,
                rowIndex: Number(tableRowIndex),
                columnIndex: Number(tableColumnIndex),
            },
            start: offset,
            end: offset,
        }
    }

    return { nodeId, start: offset, end: offset }
}

export function getSelectedNotebookMarkdown(
    selection: Selection | null,
    notebookElement: HTMLElement,
    nodes: NotebookBlockNode[],
    blockRefs: Record<string, HTMLElement | null>,
    listItemRefs: Record<string, HTMLElement | null>
): string | null {
    if (!selection || selection.rangeCount === 0 || selection.isCollapsed) {
        return null
    }

    const range = selection.getRangeAt(0)
    if (!rangeIntersectsNode(range, notebookElement)) {
        return null
    }

    // Copy and cut inside one table cell use the native clipboard, so only the selected text is copied.
    if (isRangeInsideSingleTableCell(range)) {
        return null
    }

    const selectedNodes: NotebookBlockNode[] = []
    nodes.forEach((node) => {
        const element = blockRefs[node.id]
        if (!element || !rangeIntersectsNode(range, element)) {
            return
        }

        if (isTextBlockNode(node)) {
            const selectedTextNode = getSelectedTextBlockNode(node, element, range)
            if (selectedTextNode) {
                selectedNodes.push(selectedTextNode)
            }
            return
        }

        if (node.type === 'list') {
            const selectedListNode = getSelectedListBlockNode(node, range, listItemRefs)
            if (selectedListNode) {
                selectedNodes.push(selectedListNode)
            }
            return
        }

        if (node.type === 'table') {
            selectedNodes.push(node)
            return
        }

        selectedNodes.push(node)
    })

    if (!selectedNodes.length) {
        return null
    }

    return serializeNotebookNodes(selectedNodes)
}

function isRangeInsideSingleTableCell(range: Range): boolean {
    const startCell = getElementForNode(range.startContainer)?.closest(TABLE_CELL_SELECTOR)
    return !!startCell && startCell === getElementForNode(range.endContainer)?.closest(TABLE_CELL_SELECTOR)
}

export function getSelectedTextRanges(
    selection: Selection | null,
    nodes: NotebookBlockNode[],
    blockRefs: Record<string, HTMLElement | null>
): FloatingToolbarTextRange[] {
    if (!selection || selection.rangeCount === 0 || selection.isCollapsed) {
        return []
    }

    return nodes.flatMap((node) => {
        if (!isTextBlockNode(node)) {
            return []
        }

        const element = blockRefs[node.id]
        const range = element ? getSelectionRange(element, node.id) : null
        if (!range || range.start === range.end) {
            return []
        }

        return [{ node, range }]
    })
}

export function getSelectedListItemRanges(
    selection: Selection | null,
    nodes: NotebookBlockNode[],
    listItemRefs: Record<string, HTMLElement | null>
): FloatingToolbarListItemRange[] {
    if (!selection || selection.rangeCount === 0 || selection.isCollapsed) {
        return []
    }

    return nodes.flatMap((node) => {
        if (node.type !== 'list') {
            return []
        }

        return node.items.flatMap((_, itemIndex) => {
            const element = listItemRefs[getListItemRefKey(node.id, itemIndex)]
            const range = element ? getSelectionRange(element, node.id) : null
            if (!range || range.start === range.end) {
                return []
            }

            return [{ node, itemIndex, range }]
        })
    })
}

export function getSelectedCodeRanges(
    selection: Selection | null,
    nodes: NotebookBlockNode[],
    blockRefs: Record<string, HTMLElement | null>
): FloatingToolbarCodeRange[] {
    if (!selection || selection.rangeCount === 0 || selection.isCollapsed) {
        return []
    }

    return nodes.flatMap((node) => {
        if (node.type !== 'code') {
            return []
        }

        // A Mermaid block renders a diagram whose element text is the SVG labels, not the fence source,
        // so an offset measured against it would not map to node.text. Treat the preview as atomic.
        if (isMermaidCodeBlock(node)) {
            return []
        }

        const element = blockRefs[node.id]
        const range = element ? getSelectionRange(element, node.id) : null
        if (!range || range.start === range.end) {
            return []
        }

        return [{ node, range }]
    })
}

export function getSelectedComponentNodeIds(
    selection: Selection | null,
    nodes: NotebookBlockNode[],
    blockRefs: Record<string, HTMLElement | null>
): Set<string> {
    const selectedComponentNodeIds = new Set<string>()
    if (!selection || selection.rangeCount === 0 || selection.isCollapsed) {
        return selectedComponentNodeIds
    }

    const range = selection.getRangeAt(0)
    nodes.forEach((node) => {
        if (node.type !== 'component') {
            return
        }

        const element = blockRefs[node.id]
        if (!element || !rangeIntersectsNode(range, element) || isSelectionInsideElement(selection, element)) {
            return
        }

        selectedComponentNodeIds.add(node.id)
    })

    return selectedComponentNodeIds
}

export function getFocusedComponentNode(
    element: Element | null,
    nodes: NotebookBlockNode[],
    blockRefs: Record<string, HTMLElement | null>
): NotebookComponentBlockNode | null {
    if (!(element instanceof HTMLElement)) {
        return null
    }

    return (
        nodes.find(
            (node): node is NotebookComponentBlockNode => node.type === 'component' && blockRefs[node.id] === element
        ) ?? null
    )
}

export function getComponentNodeForSelection(
    selection: Selection | null,
    nodes: NotebookBlockNode[],
    blockRefs: Record<string, HTMLElement | null>
): NotebookComponentBlockNode | null {
    if (!selection || selection.rangeCount === 0 || selection.isCollapsed) {
        return null
    }

    return (
        nodes.find((node): node is NotebookComponentBlockNode => {
            if (node.type !== 'component') {
                return false
            }

            const element = blockRefs[node.id]
            return !!element && isSelectionInsideElement(selection, element)
        }) ?? null
    )
}

export function isSelectionInsideElement(selection: Selection | null, element: HTMLElement): boolean {
    if (!selection || selection.rangeCount === 0 || selection.isCollapsed) {
        return false
    }

    const range = selection.getRangeAt(0)
    return element.contains(range.startContainer) && element.contains(range.endContainer)
}

export function selectionMatchesRange(selection: Selection | null, expectedRange: Range): boolean {
    if (!selection || selection.rangeCount === 0 || selection.isCollapsed) {
        return false
    }

    try {
        const range = selection.getRangeAt(0)
        return (
            range.compareBoundaryPoints(Range.START_TO_START, expectedRange) === 0 &&
            range.compareBoundaryPoints(Range.END_TO_END, expectedRange) === 0
        )
    } catch {
        return false
    }
}

export function isSelectionAnchoredInsideElement(selection: Selection | null, element: HTMLElement): boolean {
    return Boolean(
        selection?.anchorNode &&
        selection.focusNode &&
        element.contains(selection.anchorNode) &&
        element.contains(selection.focusNode)
    )
}

export function getSelectedTextBlockNode(
    node: NotebookTextBlockNode,
    element: HTMLElement,
    range: Range
): NotebookTextBlockNode | null {
    const selectedChildren = getSelectedInlineNodes(node.children, element, range)

    if (!selectedChildren.length) {
        return null
    }

    return { ...node, children: selectedChildren }
}

export function getSelectedListBlockNode(
    node: NotebookListBlockNode,
    range: Range,
    listItemRefs: Record<string, HTMLElement | null>
): NotebookListBlockNode | null {
    const selectedItems = node.items.flatMap((item, index) => {
        const element = item.id
            ? (listItemRefs[getListItemRefKey(node.id, item.id)] ?? listItemRefs[getListItemRefKey(node.id, index)])
            : listItemRefs[getListItemRefKey(node.id, index)]
        if (!element || !rangeIntersectsNode(range, element)) {
            return []
        }

        const selectedChildren = getSelectedInlineNodes(item.children, element, range)
        return selectedChildren.length ? [{ ...item, children: selectedChildren }] : []
    })

    if (!selectedItems.length) {
        return null
    }

    const minimumDepth = Math.min(...selectedItems.map((item) => item.depth))
    return {
        ...node,
        items: selectedItems.map((item) => ({ ...item, depth: item.depth - minimumDepth })),
    }
}

export function getSelectedInlineNodes(
    nodes: NotebookInlineNode[],
    element: HTMLElement,
    range: Range
): NotebookInlineNode[] {
    const textLength = getInlineText(nodes).length
    const selectionStart = element.contains(range.startContainer)
        ? getTextOffset(element, range.startContainer, range.startOffset)
        : 0
    const selectionEnd = element.contains(range.endContainer)
        ? getTextOffset(element, range.endContainer, range.endOffset)
        : textLength
    const normalizedStart = Math.max(0, Math.min(selectionStart, textLength))
    const normalizedEnd = Math.max(normalizedStart, Math.min(selectionEnd, textLength))
    const [, selectedAndAfter] = splitInlineNodesAt(nodes, normalizedStart)
    const [selectedChildren] = splitInlineNodesAt(selectedAndAfter, normalizedEnd - normalizedStart)

    return selectedChildren
}

export function getInlineLinkPasteResult(
    element: HTMLElement,
    nodeId: string,
    children: NotebookInlineNode[],
    plainText: string
): InlineLinkPasteResult | null {
    const href = sanitizeNotebookLinkHref(plainText)
    if (!href) {
        return null
    }

    const selection = getSelectionRange(element, nodeId)
    if (!selection) {
        return null
    }

    const textLength = getInlineText(children).length
    const selectionStart = Math.max(0, Math.min(Math.min(selection.start, selection.end), textLength))
    const selectionEnd = Math.max(selectionStart, Math.min(Math.max(selection.start, selection.end), textLength))
    if (selectionStart === selectionEnd) {
        return null
    }

    const [beforeSelection, selectionAndAfter] = splitInlineNodesAt(children, selectionStart)
    const [selectedChildren, afterSelection] = splitInlineNodesAt(selectionAndAfter, selectionEnd - selectionStart)
    if (!getInlineText(selectedChildren)) {
        return null
    }

    return {
        children: normalizeInlineNodes([
            ...beforeSelection,
            ...applyLinkMarkToInlineNodes(selectedChildren, href),
            ...afterSelection,
        ]),
        start: selectionStart,
        end: selectionEnd,
    }
}

export function rangeIntersectsNode(range: Range, node: Node): boolean {
    try {
        return range.intersectsNode(node)
    } catch {
        return false
    }
}

// Monaco belongs in this list because an embedded editor (SQLV2 and PythonV2 cells, the debug drawer)
// owns its own editing and key handling, so the notebook has to leave Cmd+A, Backspace, copy and paste
// to it rather than acting on the whole document. Tag names alone don't find it: with EditContext
// enabled, which is Monaco's default on Chromium, the focused input host is a plain
// `div.native-edit-context` instead of the legacy hidden textarea, and the DOM selection stays wherever
// it was before the editor took focus.
const NATIVE_EDITABLE_SELECTOR = 'input, textarea, select, .monaco-editor'

export function isNativeEditableElement(element: HTMLElement): boolean {
    return Boolean(element.closest(NATIVE_EDITABLE_SELECTOR))
}

export function isFormattingToolbarFocused(): boolean {
    return (
        document.activeElement instanceof HTMLElement &&
        Boolean(document.activeElement.closest('.MarkdownNotebook__format-toolbar'))
    )
}

export function findTextPosition(root: HTMLElement, offset: number): { node: Node; offset: number } {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT, {
        acceptNode: (node) =>
            node.nodeType === Node.TEXT_NODE || node instanceof HTMLBRElement
                ? NodeFilter.FILTER_ACCEPT
                : NodeFilter.FILTER_SKIP,
    })
    let remaining = offset
    let current = walker.nextNode()

    while (current) {
        const length = getInlineDOMTextLength(current)
        if (remaining <= length) {
            if (current instanceof HTMLBRElement && current.parentNode) {
                return {
                    node: current.parentNode,
                    offset: Array.from(current.parentNode.childNodes).indexOf(current) + remaining,
                }
            }
            return { node: current, offset: remaining }
        }
        remaining -= length
        current = walker.nextNode()
    }

    return { node: root, offset: root.childNodes.length }
}
