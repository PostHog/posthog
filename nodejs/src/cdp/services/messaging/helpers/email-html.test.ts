import { removeScriptLinks } from './email-html'

describe('removeScriptLinks', () => {
    it.each<{ case: string; html: string; expected: string }>([
        ...[
            'https://example.com/a?b=1&amp;c=2',
            'mailto:hello@example.com',
            'tel:+15555550100',
            'myapp://open/1',
            '#top',
            ' ht\ttps://example.com',
        ].map((href) => ({
            case: `keeps ${JSON.stringify(href)}`,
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
            'data:text/html,&lt;script&gt;alert(1)&lt;/script&gt;',
        ].map((href) => ({
            case: `blocks ${JSON.stringify(href)}`,
            html: `<a href="${href}" target="_blank">x</a>`,
            expected: '<a data-ph-blocked-link target="_blank">x</a>',
        })),
        {
            case: 'blocks an unquoted link and keeps the attribute written straight after a quoted one',
            html: '<area href=javascript:alert(1)><a href="javascript:alert(1)"title="t">x</a>',
            expected: '<area data-ph-blocked-link><a data-ph-blocked-link title="t">x</a>',
        },
        {
            case: 'blocks an SVG link',
            html: '<svg><a xlink:href="javascript:alert(1)">x</a></svg>',
            expected: '<svg><a data-ph-blocked-link>x</a></svg>',
        },
        {
            case: "blocks the link on Outlook's button drawing",
            html: '<!--[if mso]><v:roundrect href="javascript:alert(1)" arcsize="10%"><center>x</center></v:roundrect><![endif]-->',
            expected:
                '<!--[if mso]><v:roundrect data-ph-blocked-link arcsize="10%"><center>x</center></v:roundrect><![endif]-->',
        },
        {
            case: 'blocks a link inside the branch that every email app but Outlook reads',
            html: '<!--[if !mso]><!--><a href="javascript:alert(1)">x</a><!--<![endif]--><a href="https://example.com">y</a>',
            expected:
                '<!--[if !mso]><!--><a data-ph-blocked-link>x</a><!--<![endif]--><a href="https://example.com">y</a>',
        },
        {
            case: 'blocks a link after a comment that holds a quote',
            html: '<!-- <a title=" --><a href="javascript:alert(1)">x</a>',
            expected: '<!-- <a title=" --><a data-ph-blocked-link>x</a>',
        },
        {
            case: 'blocks a link after a style block that holds a quote',
            html: `<style>p:before{content:"<b x='"}</style><a href="javascript:alert(1)">x</a>`,
            expected: `<style>p:before{content:"<b x='"}</style><a data-ph-blocked-link>x</a>`,
        },
        {
            case: 'blocks a link between two SVG titles, where a title is not raw text',
            html: '<svg><title /></svg><a href="javascript:alert(1)">x</a><svg><title>t</title></svg>',
            expected: '<svg><title /></svg><a data-ph-blocked-link>x</a><svg><title>t</title></svg>',
        },
        {
            case: 'blocks a link after HTML inside SVG, whose style text holds a CDATA opener',
            html: '<svg><foreignObject><div><style>p{content:"<![CDATA["}</style></div></foreignObject></svg><a href="javascript:alert(1)">x</a><p>]]></p>',
            expected:
                '<svg><foreignObject><div><style>p{content:"<![CDATA["}</style></div></foreignObject></svg><a data-ph-blocked-link>x</a><p>]]></p>',
        },
        {
            case: 'blocks a link after CDATA directly inside an SVG description, which stays SVG',
            html: '<svg><desc><![CDATA[><style>]]></desc></svg><a href="javascript:alert(1)">x</a><style>p{}</style>',
            expected: '<svg><desc><![CDATA[><style>]]></desc></svg><a data-ph-blocked-link>x</a><style>p{}</style>',
        },
        {
            case: 'leaves a stylesheet link alone, since it opens nothing',
            html: '<link rel="stylesheet" href="data:text/css,p{}" />',
            expected: '<link rel="stylesheet" href="data:text/css,p{}" />',
        },
        {
            case: 'leaves a data image alone, since only links are checked',
            html: '<img src="data:image/png;base64,AA" />',
            expected: '<img src="data:image/png;base64,AA" />',
        },
    ])('$case', ({ html, expected }) => {
        expect(removeScriptLinks(html)).toEqual(expected)
    })
})
