import { withCheckedHogUrls } from './emailVariables'

describe('withCheckedHogUrls', () => {
    const link = '^((?:(?i:https?:|tel:)|#|/)[^\\x22\\x3c\\x3e]*|(?i:mailto:)[^\\x22\\x26\\x3c\\x3e\\x3f]*)$'
    const image = '^((?:(?i:https?:)|/)[^\\x22\\x3c\\x3e]*)$'
    const checked = (pattern: string): string => `{extractRegex(trim(f'{event.properties.url}'), '${pattern}')}`

    it.each([
        {
            case: 'inside a block only Outlook reads',
            html: '<!--[if mso]><v:fill src="{event.properties.url}" /><a href="{event.properties.url}">x</a><![endif]-->',
            expected: `<!--[if mso]><v:fill src="${checked(image)}" /><a href="${checked(link)}">x</a><![endif]-->`,
        },
        {
            case: 'inside the block every other email app reads',
            html: '<!--[if !mso]><!--><a href="{event.properties.url}">x</a><!--<![endif]-->',
            expected: `<!--[if !mso]><!--><a href="${checked(link)}">x</a><!--<![endif]-->`,
        },
        {
            case: 'but not inside a plain comment',
            html: '<!-- <a href="{event.properties.url}">x</a> -->',
            expected: '<!-- <a href="{event.properties.url}">x</a> -->',
        },
    ])('checks a variable link $case', ({ html, expected }) => {
        expect(withCheckedHogUrls(html)).toEqual(expected)
    })
})
