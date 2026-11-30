const BIDI_CONTROLS = /\p{Bidi_Control}/gu

const STRAY_FORMAT_CHARACTERS = new Set([0xad, 0x34f, 0x180e, 0x200b, 0x2060, 0x2061, 0x2062, 0x2063, 0x2064, 0xfeff])
const BLANK_GLYPHS = new Set([0x115f, 0x1160, 0x2800, 0x3164, 0xffa0, 0xfffc, 0x1d159])
const DEFAULT_IGNORABLE = /\p{Default_Ignorable_Code_Point}/u
const CONTENT = /[\p{L}\p{N}\p{P}\p{S}]/u
const LINE_BREAKS = /\r\n|[\r\n\v\f\u0085\u2028\u2029]/
const LONGEST_FILLER_RUN = 32

function codePointOf(character: string): number {
    return character.codePointAt(0) ?? 0
}

function isRemovedCharacter(character: string): boolean {
    const codePoint = codePointOf(character)
    return (
        STRAY_FORMAT_CHARACTERS.has(codePoint) ||
        (codePoint >= 0xe0000 && codePoint <= 0xe007f) ||
        (codePoint >= 0xe0100 && codePoint <= 0xe01ef)
    )
}

function isFiller(character: string): boolean {
    const codePoint = codePointOf(character)
    return BLANK_GLYPHS.has(codePoint) || DEFAULT_IGNORABLE.test(character) || !CONTENT.test(character)
}

function removeInvisibleCharacters(text: string): string {
    return Array.from(text.replace(BIDI_CONTROLS, ''))
        .filter((character) => !isRemovedCharacter(character))
        .join('')
}

function collapseLongFillerRuns(characters: string[]): string {
    const parts: string[] = []
    let run: string[] = []
    const endRun = (): void => {
        parts.push(run.length > LONGEST_FILLER_RUN ? ' ' : run.join(''))
        run = []
    }
    for (const character of characters) {
        if (isFiller(character)) {
            run.push(character)
        } else {
            endRun()
            parts.push(character)
        }
    }
    endRun()
    return parts.join('')
}

function visibleLine(line: string): string {
    const characters = Array.from(line)
    return characters.every(isFiller) ? '' : collapseLongFillerRuns(characters).trimEnd()
}

export function normalizeLinkPrompt(text: string): string {
    const lines = removeInvisibleCharacters(text).split(LINE_BREAKS).map(visibleLine)
    return lines
        .filter((line, index) => line || lines[index - 1])
        .join('\n')
        .trim()
}
