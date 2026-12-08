import { removeNonWebUrls } from './email-html'

describe('removeNonWebUrls', () => {
    it.each<{ case: string; html: string; expected: string }>([
        {
            case: 'a marked https link',
            html: '<a href="https://example.com/v?a=1&amp;b=2" data-ph-web-url>x</a>',
            expected: '<a href="https://example.com/v?a=1&amp;b=2" data-ph-web-url>x</a>',
        },
        {
            case: 'a marked http image',
            html: '<img src="http://example.com/t.png" data-ph-web-url />',
            expected: '<img src="http://example.com/t.png" data-ph-web-url />',
        },
        {
            case: 'an https link that a browser still reads through a leading space and a tab',
            html: '<a href=" ht\ttps://example.com/v" data-ph-web-url>x</a>',
            expected: '<a href=" ht\ttps://example.com/v" data-ph-web-url>x</a>',
        },
        {
            case: 'a javascript link with a leading space and mixed case',
            html: '<a href=" JavaScript:alert(1)" data-ph-web-url target="_blank">x</a>',
            expected: '<a  data-ph-web-url target="_blank">x</a>',
        },
        {
            case: 'a javascript link split by a tab',
            html: "<a href='java\tscript:alert(1)' data-ph-web-url>x</a>",
            expected: '<a  data-ph-web-url>x</a>',
        },
        {
            case: 'an entity-encoded javascript link',
            html: '<a href="java&#x73;cript:alert(1)" data-ph-web-url>x</a>',
            expected: '<a  data-ph-web-url>x</a>',
        },
        {
            case: 'a data link',
            html: '<a href="data:text/html,&lt;script&gt;alert(1)&lt;/script&gt;" data-ph-web-url>x</a>',
            expected: '<a  data-ph-web-url>x</a>',
        },
        {
            case: 'an empty link',
            html: '<a href="" data-ph-web-url>x</a>',
            expected: '<a  data-ph-web-url>x</a>',
        },
        {
            case: 'a thumbnail in a cell background and an Outlook fill',
            html: '<td background="javascript:alert(1)" data-ph-web-url bgcolor="#000000"><!--[if mso]><v:fill type="frame" src="data:image/png;base64,AA" data-ph-web-url color="#000000" /><![endif]--></td>',
            expected:
                '<td  data-ph-web-url bgcolor="#000000"><!--[if mso]><v:fill type="frame"  data-ph-web-url color="#000000" /><![endif]--></td>',
        },
        {
            case: 'a link after a comment that holds a quote',
            html: '<!-- <a title=" --><a href="javascript:alert(1)" data-ph-web-url>x</a>',
            expected: '<!-- <a title=" --><a  data-ph-web-url>x</a>',
        },
        {
            case: 'a link inside the branch that every email app but Outlook reads',
            html: '<!--[if !mso]><!--><a href="javascript:alert(1)" data-ph-web-url>x</a><!--<![endif]--><a href="https://example.com" data-ph-web-url>y</a>',
            expected:
                '<!--[if !mso]><!--><a  data-ph-web-url>x</a><!--<![endif]--><a href="https://example.com" data-ph-web-url>y</a>',
        },
        {
            case: 'a link after a style block that holds a quote',
            html: `<style>p:before{content:"<b x='"}</style><a href="javascript:alert(1)" data-ph-web-url>x</a>`,
            expected: `<style>p:before{content:"<b x='"}</style><a  data-ph-web-url>x</a>`,
        },
        {
            case: 'a link between two SVG titles, where a title is not raw text',
            html: '<svg><title /></svg><a href="javascript:alert(1)" data-ph-web-url>x</a><svg><title>t</title></svg>',
            expected: '<svg><title /></svg><a  data-ph-web-url>x</a><svg><title>t</title></svg>',
        },
        {
            case: 'a link after HTML inside SVG, whose style text holds a CDATA opener',
            html: '<svg><foreignObject><div><style>p{content:"<![CDATA["}</style></div></foreignObject></svg><a href="javascript:alert(1)" data-ph-web-url>x</a><p>]]></p>',
            expected:
                '<svg><foreignObject><div><style>p{content:"<![CDATA["}</style></div></foreignObject></svg><a  data-ph-web-url>x</a><p>]]></p>',
        },
        {
            case: 'a link after CDATA directly inside an SVG description, which stays SVG',
            html: '<svg><desc><![CDATA[><style>]]></desc></svg><a href="javascript:alert(1)" data-ph-web-url>x</a><style>p{}</style>',
            expected: '<svg><desc><![CDATA[><style>]]></desc></svg><a  data-ph-web-url>x</a><style>p{}</style>',
        },
        {
            case: 'an unmarked link whose text holds the marker name',
            html: '<a title="data-ph-web-url" href="javascript:alert(1)">x</a><img src="javascript:alert(2)" data-ph-web-url />',
            expected: '<a title="data-ph-web-url" href="javascript:alert(1)">x</a><img  data-ph-web-url />',
        },
        {
            case: 'an unmarked link, which the editor already checked',
            html: '<a href="javascript:alert(1)">x</a><a href="mailto:a@example.com" data-ph-web-url>y</a>',
            expected: '<a href="javascript:alert(1)">x</a><a  data-ph-web-url>y</a>',
        },
    ])('$case', ({ html, expected }) => {
        expect(removeNonWebUrls(html)).toEqual(expected)
    })
})
