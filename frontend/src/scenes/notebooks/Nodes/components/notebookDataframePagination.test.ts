import { NotebookDataframeResult } from '../pythonExecution'
import { getNotebookDataframePagination } from './notebookDataframePagination'

const result = (rowsShown: number, rowCount: number): NotebookDataframeResult => ({
    columns: ['a'],
    rows: Array.from({ length: rowsShown }, (_, a) => ({ a })),
    rowCount,
})

describe('getNotebookDataframePagination', () => {
    it.each([
        {
            name: 'first page of a known total',
            input: { result: result(10, 25), page: 1, hasMore: undefined },
            expected: { rangeLabel: '1-10 of 25', hasPrevious: false, hasNext: true },
        },
        {
            name: 'last partial page of a known total',
            input: { result: result(5, 25), page: 3, hasMore: undefined },
            expected: { rangeLabel: '21-25 of 25', hasPrevious: true, hasNext: false },
        },
        {
            name: 'unknown total with more rows',
            input: { result: result(10, 0), page: 2, hasMore: true },
            expected: { rangeLabel: '11-20', hasPrevious: true, hasNext: true },
        },
        {
            name: 'unknown total on its last page',
            input: { result: result(3, 0), page: 2, hasMore: false },
            expected: { rangeLabel: '11-13', hasPrevious: true, hasNext: false },
        },
        {
            name: 'no rows',
            input: { result: null, page: 1, hasMore: undefined },
            expected: { rangeLabel: 'No rows', hasPrevious: false, hasNext: false },
        },
    ])('$name', ({ input, expected }) => {
        expect(getNotebookDataframePagination({ ...input, loading: false, pageSize: 10 })).toMatchObject(expected)
    })

    it.each([
        { rowCount: 0, expected: true },
        { rowCount: 25, expected: false },
    ])('treats loading with rowCount $rowCount as initial loading: $expected', ({ rowCount, expected }) => {
        expect(
            getNotebookDataframePagination({ result: result(0, rowCount), loading: true, page: 1, pageSize: 10 })
                .isInitialLoading
        ).toBe(expected)
    })
})
