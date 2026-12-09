import { tagEmailLinks } from './email-html'

describe('tagEmailLinks', () => {
    it.each<{ case: string; html: string; expected: string }>([
        ...[
            'https://example.com/a?b=1&amp;c=2',
            'mailto:hello@example.com',
            'tel:+15555550100',
            'myapp://open/1',
            '#top',
            ' ht\ttps://example.com',
            '',
        ].map((href) => ({
            case: `keeps the link ${JSON.stringify(href)}`,
            html: `<a href="${href}" target="_blank">x</a>`,
            expected: `<a href="${href}" target="_blank">x</a>`,
        })),
        ...[
            ' JavaScript:alert(1)',
            'java\tscript:alert(1)',
            'java&#x73;cript:alert(1)',
            'vbscript:msgbox(1)',
            '\x01javascript:alert(1)',
            'javascript&colon;alert(1)',
            'java&Tab;script:alert(1)',
            '&#106avascript:alert(1)',
            ' \n DATA:text/html,x',
        ].map((href) => ({
            case: `turns off the link ${JSON.stringify(href)}`,
            html: `<a href="${href}" target="_blank">x</a>`,
            expected: `<a data-ph-blocked-href="${href}" target="_blank">x</a>`,
        })),
        {
            case: 'keeps a data image and turns off a script image, background and Outlook fill',
            html: '<img src="data:image/png;base64,AA" /><img src="javascript:alert(1)" /><td background=" javascript:alert(1)"><v:fill src="vbscript:x" /></td>',
            expected:
                '<img src="data:image/png;base64,AA" /><img data-ph-blocked-src="javascript:alert(1)" /><td data-ph-blocked-background=" javascript:alert(1)"><v:fill data-ph-blocked-src="vbscript:x" /></td>',
        },
        {
            case: 'turns off unquoted, SVG and Outlook button links, and one written straight after a quoted value',
            html: '<area href=javascript:alert(1)><a title="t"href="javascript:alert(1)">x</a><svg><a xlink:href="javascript:alert(1)">x</a></svg><!--[if mso]><v:roundrect href="javascript:alert(1)"></v:roundrect><![endif]-->',
            expected:
                '<area data-ph-blocked-href=javascript:alert(1)><a title="t"data-ph-blocked-href="javascript:alert(1)">x</a><svg><a data-ph-blocked-xlink:href="javascript:alert(1)">x</a></svg><!--[if mso]><v:roundrect data-ph-blocked-href="javascript:alert(1)"></v:roundrect><![endif]-->',
        },
        {
            case: 'turns off a link after a self-closed style in MathML that is not HTML',
            html: '<math><annotation-xml encoding="application/xml"><style /></annotation-xml></math><a href="javascript:alert(1)">x</a><style>p{}</style>',
            expected:
                '<math><annotation-xml encoding="application/xml"><style /></annotation-xml></math><a data-ph-blocked-href="javascript:alert(1)">x</a><style>p{}</style>',
        },
        {
            case: 'turns off a link after an end tag that HTML ignores and a CDATA opener',
            html: '<svg><foreignObject><div><p></div><![CDATA[<a href="javascript:alert(1)">x</a>]]>',
            expected:
                '<svg><foreignObject><div><p></div><![CDATA[<a data-ph-blocked-href="javascript:alert(1)">x</a>]]>',
        },
        {
            case: 'turns off a link after a comment that holds a quote',
            html: '<!-- <a title=" --><a href="javascript:alert(1)">x</a>',
            expected: '<!-- <a title=" --><a data-ph-blocked-href="javascript:alert(1)">x</a>',
        },
        {
            case: 'renames inside a value without joining the text around it into a new link',
            html: '<a href="src=javascript:x" javascript:alert(1)">x</a>',
            expected: '<a href="data-ph-blocked-src=javascript:x" javascript:alert(1)">x</a>',
        },
    ])('$case', ({ html, expected }) => {
        expect(tagEmailLinks(html, null, null)).toEqual(expected)
    })
})
