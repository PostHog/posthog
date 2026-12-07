const TIME_GAP_MS = 5 * 60 * 1000

export interface RhythmRow {
    fromUser: boolean
    first?: string
    last?: string
}

function parsed(at: string | undefined): number {
    return at ? Date.parse(at) : NaN
}

function newDay(at: number, above: number): boolean {
    return new Date(at).toDateString() !== new Date(above).toDateString()
}

export function timeMarks(rows: readonly RhythmRow[]): boolean[] {
    return rows.map((row, index) => {
        const at = parsed(row.first)
        if (Number.isNaN(at)) {
            return false
        }
        const above = index > 0 ? parsed(rows[index - 1].last) : NaN
        return Number.isNaN(above) || at - above > TIME_GAP_MS || newDay(at, above)
    })
}

export function turnStarts(rows: readonly RhythmRow[], marks: readonly boolean[]): boolean[] {
    return rows.map((row, index) => index > 0 && (row.fromUser !== rows[index - 1].fromUser || marks[index]))
}
