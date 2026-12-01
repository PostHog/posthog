import Papa from 'papaparse'

const MAX_REQUEST_BYTES = 19 * 1024 * 1024

export function parsePeopleCsv(text: string): Record<string, string>[] {
    const { data, errors } = Papa.parse<string[]>(text, { skipEmptyLines: true })
    const problem = errors.find((error) => error.type === 'Quotes')
    if (problem) {
        throw new Error(`Row ${(problem.row ?? 0) + 1} of the file can't be read: ${problem.message}.`)
    }
    const [headers = [], ...rows] = data
    const repeated = headers.find((header, index) => header.trim() !== '' && headers.indexOf(header) !== index)
    if (repeated !== undefined) {
        throw new Error(`Two columns are both named "${repeated}". Rename one and try again.`)
    }
    const people = rows.map((cells, index) => {
        if (cells.length !== headers.length) {
            throw new Error(
                `Row ${index + 2} of the file has ${cells.length} values, but the first row has ${headers.length} column names. Fix the row and try again.`
            )
        }
        const person: Record<string, string> = {}
        headers.forEach((header, column) => {
            if (header.trim() !== '') {
                person[header] = cells[column]
            } else if (cells[column].trim() !== '') {
                throw new Error('A column with data in it has no name. Name it and try again.')
            }
        })
        return person
    })
    if (new Blob([JSON.stringify(people)]).size > MAX_REQUEST_BYTES) {
        throw new Error('This file is too large to upload. Remove some rows or columns and try again.')
    }
    return people
}
