// Zero-width joiner (U+200D) stays: emoji sequences such as 👩‍💻 need it.
const INVISIBLE_CHARACTERS = /[​⁠﻿]/g

/** Removes the zero-width spaces, word joiners and byte order marks that copied text often carries. */
export function stripInvisibleCharacters(text: string): string {
    return text.replace(INVISIBLE_CHARACTERS, '')
}
