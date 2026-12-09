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
            case: 'after a conditional comment of any length',
            html: `<!--[if mso${' '.repeat(250)}]><a href="{event.properties.url}">x</a><![endif]-->`,
            expected: `<!--[if mso${' '.repeat(250)}]><a href="${checked(link)}">x</a><![endif]-->`,
        },
        {
            case: 'after a style whose text a later quote could otherwise run past',
            html: '<style>/* <span title=" */</style><a title=">" href="{event.properties.url}">x</a>',
            expected: `<style>/* <span title=" */</style><a title=">" href="${checked(link)}">x</a>`,
        },
        {
            case: 'after thousands of nested style openers',
            html: `<style>/* ${'<style>'.repeat(10000)} */</style><a href="{event.properties.url}">x</a>`,
            expected: `<style>/* ${'<style>'.repeat(10000)} */</style><a href="${checked(link)}">x</a>`,
        },
        {
            case: 'by dropping it after an svg style that markup and text read differently',
            html: '<svg><style/></svg><a title="</style>" href="https://example.org{event.properties.url}">x</a>',
            expected: '<svg><style/></svg><a title="</style>" href="https://example.org">x</a>',
        },
        {
            case: 'by dropping it from a plain comment or a condition, where a value could end the comment',
            html: '<!-- <a href="{event.properties.url}">x</a> --><!--[if {event.properties.url}]><![endif]-->',
            expected: '<!-- <a href="">x</a> --><!--[if ]><![endif]-->',
        },
    ])('checks a variable link $case', ({ html, expected }) => {
        expect(withCheckedHogUrls(html)).toEqual(expected)
    })
})
