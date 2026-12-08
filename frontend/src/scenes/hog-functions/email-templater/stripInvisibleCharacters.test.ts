import { stripInvisibleCharacters } from './stripInvisibleCharacters'

describe('stripInvisibleCharacters', () => {
    it.each([
        ['zero-width space', 'hi​@example.com', 'hi@example.com'],
        ['word joiner', 'Hello⁠ {{ person.name }}', 'Hello {{ person.name }}'],
        ['byte order mark', '﻿Welcome', 'Welcome'],
        ['several at once', '​﻿a⁠b​', 'ab'],
        ['emoji joined with a zero-width joiner', 'Hi 👩‍💻', 'Hi 👩‍💻'],
        ['plain text', 'Your order {{ event.properties.id }}', 'Your order {{ event.properties.id }}'],
    ])('%s', (_, input, expected) => {
        expect(stripInvisibleCharacters(input)).toBe(expected)
    })
})
