import {
    findTextPosition,
    getSelectedCodeRanges,
    getSelectedNotebookMarkdown,
    getSelectionRange,
    getTextOffset,
    restoreSelection,
    scrollNotebookSelectionIntoView,
} from './domSelection'
import { NotebookCodeBlockNode, NotebookTableBlockNode } from './types'

function codeNode(language: string, text: string): NotebookCodeBlockNode {
    return { id: 'code-1', type: 'code', language, text }
}

function selectContents(element: HTMLElement): Selection {
    const range = document.createRange()
    range.selectNodeContents(element)
    const selection = window.getSelection() as Selection
    selection.removeAllRanges()
    selection.addRange(range)
    return selection
}

describe('inline selection offsets', () => {
    afterEach(() => {
        window.getSelection()?.removeAllRanges()
        document.body.innerHTML = ''
    })

    it.each([
        ['plain text', 'abcd', 4],
        ['line breaks', 'ab<br>cd<br>ef', 8],
        ['nested marks', '<strong>ab<br><em>cd</em></strong><br><a href="https://example.com">ef</a>', 8],
        ['consecutive and edge breaks', '<br>ab<br><br>cd<br>', 8],
        ['only breaks', '<br><br>', 2],
        ['empty text', '', 0],
    ])('reads and restores every position in %s', (_, html, length) => {
        const element = document.createElement('p')
        element.innerHTML = html
        document.body.appendChild(element)

        expect(getTextOffset(element, element, element.childNodes.length)).toBe(length)
        for (let offset = 0; offset <= length; offset++) {
            const position = findTextPosition(element, offset)
            expect(getTextOffset(element, position.node, position.offset)).toBe(offset)
            restoreSelection(element, offset, length)
            expect(getSelectionRange(element, 'paragraph')).toEqual({ nodeId: 'paragraph', start: offset, end: length })
        }
    })

    it.each([
        ['visible', 150, 150, 300, 50],
        ['above', 150, 80, 280, 50],
        ['below', 150, 330, 350, 50],
        ['left', 80, 150, 300, 30],
        ['right', 330, 150, 300, 81],
    ])('scrolls only enough to reveal a %s caret in a long block', (_, x, y, expectedTop, expectedLeft) => {
        const scroller = document.createElement('div')
        scroller.style.overflowY = 'auto'
        scroller.style.overflowX = 'auto'
        const element = document.createElement('p')
        element.textContent = 'Text in a long cell'
        scroller.appendChild(element)
        document.body.appendChild(scroller)
        Object.defineProperties(scroller, {
            clientHeight: { value: 200 },
            clientWidth: { value: 200 },
        })
        scroller.getBoundingClientRect = () => new DOMRect(100, 100, 200, 200)
        scroller.scrollTop = 300
        scroller.scrollLeft = 50
        restoreSelection(element, 8, 8)
        const range = window.getSelection()!.getRangeAt(0)
        range.getBoundingClientRect = () =>
            new DOMRect(x - (scroller.scrollLeft - 50), y - (scroller.scrollTop - 300), 1, 20)

        scrollNotebookSelectionIntoView(element)

        expect(scroller.scrollTop).toBe(expectedTop)
        expect(scroller.scrollLeft).toBe(expectedLeft)
        expect(getSelectionRange(element, 'paragraph')).toEqual({ nodeId: 'paragraph', start: 8, end: 8 })
    })

    it('includes line breaks when a selection extends past the block', () => {
        const element = document.createElement('p')
        element.innerHTML = 'ab<br>cd'
        const next = document.createElement('p')
        next.textContent = 'next'
        document.body.append(element, next)
        const range = document.createRange()
        range.setStart(element.lastChild!, 1)
        range.setEnd(next.firstChild!, 2)
        window.getSelection()!.addRange(range)

        expect(getSelectionRange(element, 'paragraph')).toEqual({ nodeId: 'paragraph', start: 4, end: 5 })
    })
})

describe('getSelectedCodeRanges', () => {
    afterEach(() => {
        window.getSelection()?.removeAllRanges()
        document.body.innerHTML = ''
    })

    it.each([
        {
            label: 'rendered Mermaid preview',
            language: 'mermaid',
            source: 'flowchart LR; A-->B',
            elementText: 'A B',
            expectedRanges: 0,
        },
        {
            label: 'editable JavaScript source',
            language: 'js',
            source: 'const answer = 42',
            elementText: 'const answer = 42',
            expectedRanges: 1,
        },
    ])('$label yields $expectedRanges code range(s)', ({ language, source, elementText, expectedRanges }) => {
        const node = codeNode(language, source)
        const element = document.createElement('div')
        element.textContent = elementText
        document.body.appendChild(element)

        const selection = selectContents(element)

        expect(getSelectedCodeRanges(selection, [node], { 'code-1': element })).toHaveLength(expectedRanges)
    })
})

describe('getSelectedNotebookMarkdown in tables', () => {
    afterEach(() => {
        window.getSelection()?.removeAllRanges()
        document.body.innerHTML = ''
    })

    it.each([
        { label: 'part of one cell', endCellIndex: 0, endOffset: 3, expected: null },
        { label: 'two cells', endCellIndex: 1, endOffset: 2, expected: '| Name | Value |\n| --- | --- |' },
    ])('copies the right content for a selection across $label', ({ endCellIndex, endOffset, expected }) => {
        const table: NotebookTableBlockNode = {
            id: 'table-1',
            type: 'table',
            headers: [{ children: [{ type: 'text', text: 'Name' }] }, { children: [{ type: 'text', text: 'Value' }] }],
            rows: [],
        }
        const notebookElement = document.createElement('div')
        const tableElement = document.createElement('div')
        const cells = table.headers.map((header, columnIndex) => {
            const cell = document.createElement('div')
            cell.dataset.markdownNotebookTableSection = 'header'
            cell.dataset.markdownNotebookTableRowIndex = '0'
            cell.dataset.markdownNotebookTableColumnIndex = String(columnIndex)
            cell.textContent = header.children[0].type === 'text' ? header.children[0].text : ''
            return cell
        })
        tableElement.append(...cells)
        notebookElement.appendChild(tableElement)
        document.body.appendChild(notebookElement)

        const range = document.createRange()
        range.setStart(cells[0].firstChild!, 1)
        range.setEnd(cells[endCellIndex].firstChild!, endOffset)
        const selection = window.getSelection()!
        selection.removeAllRanges()
        selection.addRange(range)

        const markdown = getSelectedNotebookMarkdown(
            selection,
            notebookElement,
            [table],
            { [table.id]: tableElement },
            {}
        )
        expect(markdown?.trim() ?? null).toEqual(expected)
    })
})
