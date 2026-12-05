import { RowFilter } from '~/types'

import {
    buildRowFilterColumns,
    classifyColumnType,
    hasPipelineRowFilters,
    isMultiValueOperator,
    isRowFilterPushedDown,
    parseInList,
    validateInListValue,
    validateRowFilters,
} from './rowFilterUtils'

describe('rowFilterUtils', () => {
    describe('isMultiValueOperator', () => {
        it('is true only for IN / NOT IN', () => {
            expect(isMultiValueOperator('IN')).toBe(true)
            expect(isMultiValueOperator('NOT IN')).toBe(true)
            expect(isMultiValueOperator('=')).toBe(false)
            expect(isMultiValueOperator('>')).toBe(false)
        })
    })

    describe('parseInList', () => {
        it.each([
            ['1,2,3', ['1', '2', '3']],
            ['1, 2, 3', ['1', '2', '3']],
            ['  1 , 2 ,3 ', ['1', '2', '3']],
            ["'abc','cde'", ['abc', 'cde']],
            ["'abc', 'cde'", ['abc', 'cde']],
            ["'a,b','c'", ['a,b', 'c']],
            ["'o''brien'", ["o'brien"]],
            ['', []],
        ])('parses %p', (raw, expected) => {
            expect(parseInList(raw)).toEqual(expected)
        })

        it('throws on an unterminated quote', () => {
            expect(() => parseInList("'abc")).toThrow()
        })
    })

    describe('validateInListValue', () => {
        it('accepts a valid integer list', () => {
            expect(validateInListValue('integer', '1, 2, 3')).toBeNull()
        })

        it('accepts a valid string list', () => {
            expect(validateInListValue('string', "'a','b'")).toBeNull()
        })

        it('rejects an empty list', () => {
            expect(validateInListValue('integer', '')).toBe('Enter at least one value')
        })

        it('rejects a blank element', () => {
            expect(validateInListValue('integer', '1,,2')).toBe('The list has an empty value')
        })

        it('rejects a non-integer element', () => {
            expect(validateInListValue('integer', '1, abc, 3')).toContain('not a whole number')
        })

        it('rejects an unterminated quote', () => {
            expect(validateInListValue('string', "'abc")).toBe('Unterminated quote in list')
        })

        it('validates boolean elements as true/false', () => {
            expect(validateInListValue('boolean', 'true, false')).toBeNull()
            expect(validateInListValue('boolean', 'yes, no')).toContain('must be true or false')
        })
    })

    describe('validateRowFilters with IN operators', () => {
        const context = { availableColumns: [{ name: 'id', data_type: 'integer' }] }

        it('passes a valid IN filter', () => {
            const filters: RowFilter[] = [{ column: 'id', operator: 'IN', value: '1, 2, 3' }]
            expect(validateRowFilters(filters, context)).toEqual({})
        })

        it('flags an invalid IN element', () => {
            const filters: RowFilter[] = [{ column: 'id', operator: 'NOT IN', value: '1, x' }]
            expect(Object.keys(validateRowFilters(filters, context))).toEqual(['0'])
        })

        it('rejects operators outside column.operators when restricted', () => {
            const restricted = {
                availableColumns: [{ name: 'created_at', data_type: 'timestamp', operators: ['>', '>='] }],
            }
            const filters: RowFilter[] = [{ column: 'created_at', operator: '!=', value: '2024-01-01' }]
            expect(validateRowFilters(filters, restricted)[0]).toContain('not supported')
        })
    })

    describe('classifyColumnType for PyArrow types', () => {
        it.each([
            ['large_string', 'string'],
            ['utf8', 'string'],
            ['large_utf8', 'string'],
            ['decimal128(10, 2)', 'numeric'],
            ['decimal256(38, 10)', 'numeric'],
            ['float16', 'numeric'],
            ['halffloat', 'numeric'],
            ['date32[day]', 'date'],
            ['date64[ms]', 'date'],
            ['timestamp[us, tz=UTC]', 'timestamp'],
            ['timestamp[ns]', 'timestamp'],
            ['struct<a: int64>', 'unknown'],
            ['list<item: string>', 'unknown'],
            ['map<string, int64>', 'unknown'],
            ['integer[]', 'unknown'],
            ['text[]', 'unknown'],
            ['varchar(255)[]', 'unknown'],
            ['timestamp[]', 'unknown'],
            ['integer[3]', 'unknown'],
        ] as const)('classifies %p as %p', (rawType, expected) => {
            expect(classifyColumnType(rawType)).toBe(expected)
        })
    })

    describe('buildRowFilterColumns and pushdown detection', () => {
        const pushdown = [{ name: 'created_at', data_type: 'timestamp', operators: ['>', '>=', '<', '<='] }]
        const observed = [
            { name: 'id', data_type: 'int64' },
            { name: 'created_at', data_type: 'string' },
            { name: 'status', data_type: 'large_string' },
        ]

        it('returns observed columns for full-pushdown and fallback-only sources', () => {
            expect(buildRowFilterColumns(observed, null)).toEqual(observed)
            expect(buildRowFilterColumns(observed, [])).toEqual(observed)
        })

        it('restricts to pushdown columns and operators before first sync', () => {
            expect(buildRowFilterColumns([], pushdown)).toEqual(pushdown)
        })

        it('unions pushdown and observed columns after first sync with pushdown type precedence and all operators', () => {
            expect(buildRowFilterColumns(observed, pushdown)).toEqual([
                { name: 'created_at', data_type: 'timestamp' },
                { name: 'id', data_type: 'int64' },
                { name: 'status', data_type: 'large_string' },
            ])
        })

        it('detects whether filters run at the source or in the pipeline', () => {
            const pushedFilter: RowFilter = { column: 'created_at', operator: '>=', value: '2024-01-01' }
            const nonPushdownOp: RowFilter = { column: 'created_at', operator: '!=', value: '2024-01-01' }
            const nonPushdownCol: RowFilter = { column: 'status', operator: '=', value: 'paid' }

            expect(isRowFilterPushedDown(nonPushdownCol, null)).toBe(true)
            expect(hasPipelineRowFilters([nonPushdownCol], null)).toBe(false)

            expect(isRowFilterPushedDown(pushedFilter, pushdown)).toBe(true)
            expect(isRowFilterPushedDown(nonPushdownOp, pushdown)).toBe(false)
            expect(isRowFilterPushedDown(nonPushdownCol, pushdown)).toBe(false)
            expect(hasPipelineRowFilters([pushedFilter], pushdown)).toBe(false)
            expect(hasPipelineRowFilters([pushedFilter, nonPushdownCol], pushdown)).toBe(true)

            expect(isRowFilterPushedDown(pushedFilter, [])).toBe(false)
            expect(hasPipelineRowFilters([pushedFilter], [])).toBe(true)
        })
    })
})
