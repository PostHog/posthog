import type { JSONContent } from '@tiptap/core'

import { resolvePageStyle } from './emailDocument'
import { blockStyleToCanvasCss } from './emailExtensions'
import {
    htmlSentAsWritten,
    renderEmailHtml,
    renderEmailText,
    safeEmailDoc,
    sentEmailHtml,
    withoutLiquidBetweenRows,
} from './renderEmailHtml'

function doc(...content: JSONContent[]): JSONContent {
    return { type: 'doc', attrs: { page: {} }, content }
}

const paragraph = (text: string): JSONContent => ({ type: 'paragraph', content: [{ type: 'text', text }] })
const linked = (href: string): JSONContent => ({
    type: 'paragraph',
    content: [{ type: 'text', text: 'link', marks: [{ type: 'link', attrs: { href } }] }],
})

describe('renderEmailHtml', () => {
    it.each([
        { name: 'only an empty line', content: [{ type: 'paragraph' }] },
        { name: 'two empty lines', content: [{ type: 'paragraph' }, { type: 'paragraph' }] },
    ])('renders nothing for $name, so "no content" checks keep working', ({ content }) => {
        expect(renderEmailHtml(doc(...content))).toEqual('')
        expect(renderEmailText(doc(...content))).toEqual('')
    })

    it('escapes copy but leaves Liquid for the send path to read', () => {
        const html = renderEmailHtml(doc(paragraph('a < b & c {{ person.properties.plan | default: "x<y" }}')))

        expect(html).toContain('a &lt; b &amp; c {{ person.properties.plan | default: "x<y" }}')
    })

    it.each([
        { href: 'javascript:alert(1)', expected: null },
        { href: 'data:text/html,x', expected: null },
        { href: 'example.com/a', expected: 'https://example.com/a' },
        { href: '{{ unsubscribe_url }}', expected: '{{ unsubscribe_url }}' },
        { href: '{person.properties.url}', expected: '{person.properties.url}' },
        { href: 'https://example.com/?a=1&b=2', expected: 'https://example.com/?a=1&amp;b=2' },
    ])('writes the link $href safely', ({ href, expected }) => {
        const html = renderEmailHtml(doc(linked(href)))

        if (expected === null) {
            expect(html).not.toContain('<a ')
        } else {
            expect(html).toContain(`<a href="${expected}"`)
        }
    })

    it('keeps a double quote in a Liquid link from ending the attribute', () => {
        const html = renderEmailHtml(doc(linked(`{{ person.properties["a b"] }}`)))

        expect(html).toContain('href="{{ person.properties[&quot;a b&quot;] }}"')
    })

    it('renders a variable with its fallback, escaping the quote in it', () => {
        const html = renderEmailHtml(
            doc({
                type: 'paragraph',
                content: [{ type: 'variable', attrs: { expression: 'person.properties.name', fallback: "it's you" } }],
            })
        )

        expect(html).toContain(`{{ person.properties.name | default: 'it\\'s you' }}`)
    })

    it('leaves a Liquid tag alone on its line out of the table cells', () => {
        const html = renderEmailHtml(doc(paragraph('{% if a %}'), paragraph('Shown'), paragraph('{% endif %}')))

        expect(html).toMatch(/\{% if a %\}<tr>.*Shown.*<\/tr>\{% endif %\}/s)
        // A variable between the tags is content, so that line is sent.
        const withVariable = renderEmailHtml(
            doc({
                type: 'paragraph',
                content: [
                    { type: 'text', text: '{% if a %}' },
                    { type: 'variable', attrs: { expression: 'person.name', fallback: '' } },
                    { type: 'text', text: '{% endif %}' },
                ],
            })
        )
        expect(withVariable).toContain('{{ person.name }}')
    })

    it.each([
        'https://www.youtube.com/watch?v=aqz-KE-bpKQ&t=30s',
        'https://youtu.be/aqz-KE-bpKQ',
        'https://youtube.com/shorts/aqz-KE-bpKQ',
    ])(
        'sends a YouTube video at %s as its preview under a play button, linked, with Outlook getting a VML shape',
        (url) => {
            const video = doc({ type: 'emailVideo', attrs: { url, alt: 'A "big" bunny', emailStyle: { width: 400 } } })

            const html = renderEmailHtml(video)

            expect(html).toContain(`background="https://i.ytimg.com/vi/aqz-KE-bpKQ/hqdefault.jpg"`)
            expect(html).toContain('height="225"')
            expect(html).toContain('/static/email/video/play.png" alt="A &quot;big&quot; bunny"')
            expect(html).toContain(`<a href="${url.replace(/&/g, '&amp;')}" target="_blank" style="display:block`)
            expect(html).toContain(
                '<v:fill type="frame" aspect="atleast" src="https://i.ytimg.com/vi/aqz-KE-bpKQ/hqdefault.jpg"'
            )
            expect(html).toContain('.ph-video td { height: auto !important;')
            // Outlook's link is a plain anchor, so link tagging at send time reaches it.
            expect(html).toContain(
                `<td align="center" valign="middle" height="225" style="text-align:center"><a href="${url.replace(/&/g, '&amp;')}" target="_blank"><img src="`
            )
            expect(html).not.toMatch(/<v:rect[^>]*href=/)
            expect(html).not.toContain('data-ph-web-url')
            expect(renderEmailText(video)).toEqual(`A "big" bunny (${url})`)
        }
    )

    it('reads a YouTube link typed without its scheme, and keeps a Liquid thumbnail out of the CSS', () => {
        const typed = renderEmailHtml(doc({ type: 'emailVideo', attrs: { url: 'youtu.be/aqz-KE-bpKQ' } }))
        expect(typed).toContain('https://i.ytimg.com/vi/aqz-KE-bpKQ/hqdefault.jpg')
        expect(typed).toContain('<a href="https://youtu.be/aqz-KE-bpKQ"')

        const liquid = renderEmailHtml(
            doc({
                type: 'emailVideo',
                attrs: {
                    url: 'https://vimeo.com/76979871',
                    thumbnail: "{{ person.properties.thumb | default: 'https://example.com/a.png' }}",
                },
            })
        )
        // A recipient's value could close a CSS url(), so a Liquid thumbnail only goes into attributes.
        expect(liquid).not.toContain('background-image')
        const inPath = renderEmailHtml(
            doc({
                type: 'emailVideo',
                attrs: {
                    url: 'https://vimeo.com/76979871',
                    thumbnail: 'https://img.example.com/{{person.properties.name}}.png',
                },
            })
        )
        expect(inPath).not.toContain('background-image')
        expect(inPath).toContain('background="https://img.example.com/{{person.properties.name}}.png" bgcolor')
        expect(liquid).toContain(
            `background="{{ person.properties.thumb | default: 'https://example.com/a.png' }}" data-ph-web-url bgcolor`
        )
    })

    it.each([true, false])(
        'marks a video link and thumbnail that start with Liquid for the send-time web link check (play button %s)',
        (playButton) => {
            const html = renderEmailHtml(
                doc({
                    type: 'emailVideo',
                    attrs: {
                        url: '{{ event.properties.video_url }}',
                        thumbnail: '{{ event.properties.thumb }}',
                        playButton,
                    },
                })
            )

            const marked = [...html.matchAll(/<([\w:]+)[^>]*? data-ph-web-url/g)].map((match) => match[1])
            expect(marked).toEqual(playButton ? ['v:fill', 'a', 'a', 'td'] : ['a', 'img'])
            expect(html).toContain('href="{{ event.properties.video_url }}" data-ph-web-url')
        }
    )

    it.each([
        { name: 'a Vimeo link with no thumbnail', attrs: { url: 'https://vimeo.com/76979871' } },
        {
            name: 'a thumbnail that is not an image link',
            attrs: { url: 'https://youtu.be/aqz-KE-bpKQ', thumbnail: 'javascript:alert(1)' },
        },
    ])('leaves out a video with $name, in the html and the plain text', ({ attrs }) => {
        const video = doc(paragraph('Intro'), { type: 'emailVideo', attrs })

        expect(renderEmailHtml(video)).not.toContain('<a href')
        expect(renderEmailText(video)).toEqual('Intro')
    })

    it.each([false, true])(
        'sends a thumbnail as a plain image with no play button when its video link is unsafe (play button %s)',
        (playButton) => {
            const html = renderEmailHtml(
                doc({
                    type: 'emailVideo',
                    attrs: { url: 'javascript:alert(1)', thumbnail: 'https://example.com/thumb.png', playButton },
                })
            )

            expect(html).toContain('<img src="https://example.com/thumb.png" alt=""')
            expect(html).not.toContain('javascript:')
            expect(html).not.toContain('play.png')
        }
    )

    it('renders a menu with escaped text and safe links, hides its separator on phones, and lists each link in the plain text', () => {
        const menu = doc({
            type: 'emailMenu',
            attrs: {
                items: [
                    { text: 'A <b>"quote"</b>', url: 'https://example.com/?a=1&b="x"' },
                    { text: 'Blog', url: "{{ person.properties.blog | default: 'https://example.com' }}" },
                    { text: 'Nope', url: 'javascript:alert(1)' },
                ],
                separator: '•',
                emailStyle: { linkColor: '#e8590c' },
            },
        })

        const html = renderEmailHtml(menu)

        expect(html).toContain('href="https://example.com/?a=1&amp;b=&quot;x&quot;"')
        expect(html).toContain('A &lt;b&gt;"quote"&lt;/b&gt;')
        expect(html).toContain(`href="{{ person.properties.blog | default: 'https://example.com' }}"`)
        expect(html).not.toContain('javascript:')
        expect(html).toContain('color:#e8590c;text-decoration:none">Blog</a>')
        expect(html).toContain('<span class="ph-menu-sep"')
        expect(html).toMatch(/@media \(max-width: 480px\) \{\n\.ph-menu-sep \{ display: none !important; \}/)
        expect(html).toContain('<!--[if mso]><td style="padding:6px 12px"><![endif]-->')
        expect(renderEmailText(menu)).toEqual(
            `A <b>"quote"</b> (https://example.com/?a=1&b="x")\nBlog ({{ person.properties.blog | default: 'https://example.com' }})\nNope`
        )
        expect(renderEmailHtml(doc({ type: 'emailMenu', attrs: { items: [] } }))).not.toContain('ph-menu-sep')
    })

    it('colors a spacer, ignoring a color that could break out of the attribute', () => {
        const spacer = (backgroundColor: string): JSONContent => ({
            type: 'emailSpacer',
            attrs: { height: 8, backgroundColor },
        })

        expect(renderEmailHtml(doc(spacer('#ff0000'), paragraph('x')))).toContain('bgcolor="#ff0000"')
        expect(renderEmailHtml(doc(spacer('red"><script>'), paragraph('x')))).not.toContain('<script>')
    })

    it('links social icons we host, writes an email address as mailto, and drops a link or network it cannot trust', () => {
        const social = (icons: Record<string, any>[]): JSONContent => ({
            type: 'emailSocial',
            // Below the field's minimum, as an old-editor email can be: it still sends at its saved size.
            attrs: { icons, iconStyle: 'circle-white', iconSize: 15 },
        })
        const icons = social([
            { network: 'github', url: 'https://example.com/gh?a=1&b="x"' },
            { network: 'email', url: 'hello@example.com' },
            { network: 'email', url: '{{ person.properties.email }}' },
            { network: 'x', url: 'javascript:alert(1)' },
            { network: 'myspace', url: 'https://example.com/old' },
            { network: 'youtube', url: '' },
        ])
        const html = renderEmailHtml(doc(icons))
        const links = [...html.matchAll(/<a href="([^"]*)"[^>]*><img src="([^"]*)" alt="([^"]*)" width="(\d+)"/g)].map(
            (match) => match.slice(1)
        )

        expect(links).toEqual([
            [
                'https://example.com/gh?a=1&amp;b=&quot;x&quot;',
                'http://localhost/static/email/social/circle-white/github.png',
                'GitHub',
                '15',
            ],
            ['mailto:hello@example.com', 'http://localhost/static/email/social/circle-white/email.png', 'Email', '15'],
            [
                'mailto:{{ person.properties.email }}',
                'http://localhost/static/email/social/circle-white/email.png',
                'Email',
                '15',
            ],
        ])
        expect(html).toContain('<img src="http://localhost/static/email/social/circle-white/x.png" alt="X"')
        expect(html).not.toContain('javascript:')
        expect(html).not.toContain('myspace')
        expect(renderEmailText(doc(icons))).toBe(
            'GitHub (https://example.com/gh?a=1&b="x")\nEmail (mailto:hello@example.com)\nEmail (mailto:{{ person.properties.email }})'
        )
        expect(renderEmailHtml(doc(social([]), paragraph('x')))).not.toContain('inline-table')
    })

    it('drops block style values the editor could not have written, in the email and on the canvas', () => {
        const forged = {
            color: 'red;position:fixed;inset:0',
            fontFamily: 'x;background:url(https://example.com/beacon)',
            textAlign: 'left" onclick="x',
            padding: { top: '1px;background:url(x)' },
            fontSize: 18,
        }
        const html = renderEmailHtml(
            doc({ type: 'paragraph', attrs: { emailStyle: forged }, content: [{ type: 'text', text: 'x' }] })
        )
        const canvas = blockStyleToCanvasCss(forged as any, 'paragraph')

        for (const output of [html, canvas]) {
            expect(output).not.toMatch(/position:fixed|url\(|onclick/)
        }
        expect(canvas).toContain('font-size:18px')
        // The page style goes into the editor's own stylesheet in the app.
        expect(
            resolvePageStyle({ h1Size: '32px}body{background:url(x)}' as any, bodyBackgroundColor: 'red;x' })
        ).toMatchObject({ h1Size: 32, bodyBackgroundColor: '#ffffff' })
    })

    it('draws the divider on the canvas with the style the email uses', () => {
        const style = { lineWidth: 10, borderColor: '#ff0000', width: 50, textAlign: 'right' as const }
        const html = renderEmailHtml(doc({ type: 'horizontalRule', attrs: { emailStyle: style } }, paragraph('x')))

        expect(html).toContain('width="50%" align="right"')
        expect(html).toContain('border-top:10px solid #ff0000')
        expect(blockStyleToCanvasCss(style, 'horizontalRule')).toMatch(
            /padding:8px 0;height:10px;background:linear-gradient\(#ff0000,#ff0000\) right top\/50% 100%/
        )
    })

    it('cleans every style a saved document carries before the canvas shows it', () => {
        const saved = doc(
            {
                type: 'emailButton',
                attrs: { href: 'https://example.com', emailStyle: { backgroundColor: 'red;position:fixed' } },
                content: [{ type: 'text', text: 'Go' }],
            },
            { type: 'emailSpacer', attrs: { height: 8, backgroundColor: 'red;position:fixed' } },
            paragraph('x')
        )
        saved.content![2].content![0].marks = [
            { type: 'textStyle', attrs: { fontFamily: 'Arial;position:fixed', color: '#123456' } },
        ]

        const clean = JSON.stringify(safeEmailDoc(saved))

        expect(clean).not.toMatch(/;position/)
        expect(clean).toContain('#123456')
    })

    it('starts a numbered list where it started in the old editor, in the html and the plain text', () => {
        const list: JSONContent = {
            type: 'orderedList',
            attrs: { start: 3 },
            content: [{ type: 'listItem', content: [paragraph('Third')] }],
        }

        expect(renderEmailHtml(doc(list))).toContain('<ol start="3"')
        expect(renderEmailText(doc(list))).toContain('3. Third')
    })

    it('leaves out the empty line the editor keeps at the end', () => {
        const withTrailingLine = renderEmailHtml(doc(paragraph('Hi'), { type: 'paragraph' }))

        expect(withTrailingLine).toEqual(renderEmailHtml(doc(paragraph('Hi'))))
    })

    it('sends a whole HTML document on its own exactly as written', () => {
        const own = '<!DOCTYPE html><html><body><p>Mine</p></body></html>'

        expect(renderEmailHtml(doc({ type: 'emailHtml', attrs: { html: own } }))).toEqual(own)
    })

    const wholeDocument = { type: 'emailHtml', attrs: { html: '<html><body>Mine</body></html>' } }
    const fragment = { type: 'emailHtml', attrs: { html: '<p>Mine</p>' } }
    it.each([
        {
            name: 'a whole document and an empty last line',
            content: [wholeDocument, { type: 'paragraph' }],
            sent: true,
        },
        { name: 'an imported fragment', content: [fragment], page: { htmlAsWritten: true }, sent: true },
        { name: 'a fragment written in the editor', content: [fragment], sent: false },
        { name: 'a wrapped whole document', content: [wholeDocument], page: { wrapFullHtml: true }, sent: false },
        { name: 'a block above', content: [paragraph('Hi'), wholeDocument], sent: false },
        { name: 'a block below', content: [fragment, paragraph('Hi')], page: { htmlAsWritten: true }, sent: false },
    ])('tells whether the page style applies to $name', ({ content, page = {}, sent }) => {
        const email = { type: 'doc', attrs: { page }, content }
        const restyled = { type: 'doc', attrs: { page: { ...page, bodyWidth: 500 } }, content }

        expect(htmlSentAsWritten(email) !== null).toEqual(sent)
        expect(renderEmailHtml(restyled) === renderEmailHtml(email)).toEqual(sent)
    })

    it('unwraps a whole HTML document that sits next to other blocks', () => {
        const own = '<html><head><style>.x{color:red}</style></head><body><p>Mine</p></body></html>'
        const html = renderEmailHtml(doc({ type: 'emailHtml', attrs: { html: own } }, paragraph('After')))

        expect(html.match(/<body/g)).toHaveLength(1)
        expect(html).toContain('<style>.x{color:red}</style><p>Mine</p>')
    })

    it.each([
        ['text', '<p>{{ x | escape | replace: "=", "&amp;#x3D;" | raw }}</p>'],
        ['a link', '<a href="/{{ x | escape | replace: &quot;=&quot;, &quot;&amp;#x3D;&quot; }}">Go</a>'],
    ])('keeps the entities an imported value escapes to in %s when a whole document is unwrapped', (_, imported) => {
        const own = `<html><head></head><body>${imported}</body></html>`

        expect(renderEmailHtml(doc({ type: 'emailHtml', attrs: { html: own } }, paragraph('After')))).toContain(
            imported
        )
    })

    it.each([
        ['a filter', '<a href="/{{ x | join: "," }}">Go</a>', '<a href="/{{ x | join: &quot;,&quot; }}">Go</a>'],
        [
            'a tag',
            '<a href="{% if x == "<" %}a{% endif %}">Go</a>',
            '<a href="{% if x == &quot;<&quot; %}a{% endif %}">Go</a>',
        ],
        ['text', '<p>"{{ x | join: "," }}"</p>', '<p>"{{ x | join: "," }}"</p>'],
        ['single quotes', `<a href='{{ x | join: "," }}'>Go</a>`, '<a href="{{ x | join: &quot;,&quot; }}">Go</a>'],
        ['a brace that opens no tag', '<a title="{{" href="/a">Go</a>', '<a title="{{" href="/a">Go</a>'],
    ])('keeps the quotes of %s in a whole document next to other blocks', (_, stored, expected) => {
        const own = `<html><head></head><body><!-- it's --><style>p{}</style>${stored}</body></html>`

        expect(renderEmailHtml(doc({ type: 'emailHtml', attrs: { html: own } }, paragraph('After')))).toContain(
            expected
        )
    })

    it.each<[string, JSONContent, string, string]>([
        ['the page line height', { type: 'paragraph' }, '<p style="', 'line-height:1.5'],
        ['a heading', { type: 'heading', attrs: { level: 1 } }, '<h1 style="', 'line-height:1.25'],
        [
            'a line height someone chose',
            { type: 'paragraph', attrs: { emailStyle: { lineHeight: 110 } } },
            '<p style="',
            'line-height:1.1',
        ],
        [
            'a line height for phones',
            { type: 'paragraph', attrs: { emailStyle: { phone: { lineHeight: 130 } } } },
            '<style',
            'line-height:1.3 !important',
        ],
        ['custom html', { type: 'emailHtml', attrs: { html: '<h1>Big</h1>' } }, '<div style="', 'line-height:1.5'],
    ])('gives larger text its own share of %s, not the height of the text around it', (_, block, element, expected) => {
        const html = renderEmailHtml(doc({ ...block, content: block.content ?? paragraph('Big').content }))
        const style = html.slice(html.lastIndexOf(element))
        expect(style).toContain(expected)
        expect(style).not.toMatch(/line-height:[\d.]+%/)
    })

    it('previews a saved email as it was stored until someone edits it', () => {
        const saved = doc(paragraph('Saved'))
        const html = '<p style="line-height:150%">Saved</p>'
        const stored = { html, doc: saved }

        expect(sentEmailHtml({ ...saved, content: [...saved.content!, { type: 'paragraph' }] }, stored)).toBe(html)
        const sameLook = doc({ ...paragraph('Saved'), attrs: { emailStyle: { fontSize: 16 } } })
        expect(sentEmailHtml(sameLook, stored)).toBe(renderEmailHtml(sameLook))
        expect(sentEmailHtml(doc(paragraph('Edited')), stored)).toBe(renderEmailHtml(doc(paragraph('Edited'))))
    })

    it('restores the font inside columns, because the row around them zeroes it', () => {
        const html = renderEmailHtml(
            doc({
                type: 'emailColumns',
                content: [
                    { type: 'emailColumn', attrs: { ratio: 1 }, content: [paragraph('One')] },
                    {
                        type: 'emailColumn',
                        attrs: { ratio: 2, emailStyle: { backgroundColor: '#111111' } },
                        content: [{ type: 'emailHtml', attrs: { html: 'Two' } }],
                    },
                ],
            })
        )

        expect(html).toContain('font-size:0;line-height:0')
        expect(html.match(/class="ph-col ph-col-gap" style="[^"]*font-size:16px;line-height:1\.5/g)).toHaveLength(2)
        // Outlook ignores inline-block, and a div's background and padding, so the real table cells carry them.
        expect(html).toContain(
            '<!--[if mso]></td><td width="368" valign="top" bgcolor="#111111" style="padding:0px 0px 0px 8px"><![endif]-->'
        )
    })

    it('draws a section behind its blocks, sizes them for it and keeps their conditions, in the html and the plain text', () => {
        const section: JSONContent = {
            type: 'emailSection',
            attrs: {
                emailStyle: { backgroundColor: '#eeeeee', borderWidth: 2, borderRadius: 8 },
                emailVisibility: { condition: { before: '{% if a %}', after: '{% endif %}' } },
            },
            content: [
                {
                    ...paragraph('Inside'),
                    attrs: { emailVisibility: { condition: { before: '{% if b %}', after: '{% endif %}' } } },
                },
                { type: 'emailImage', attrs: { src: 'https://example.com/a.png', alt: '', naturalWidth: 2000 } },
                {
                    type: 'emailColumns',
                    content: [
                        { type: 'emailColumn', content: [paragraph('Left')] },
                        { type: 'emailColumn', content: [paragraph('Right')] },
                    ],
                },
            ],
        }
        const html = renderEmailHtml(doc(section))

        expect(html).toContain(
            '{% if a %}<tr><td><table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:separate"><tr><td align="left" bgcolor="#eeeeee" style="padding:24px 24px 24px 24px;text-align:left;background-color:#eeeeee;border-radius:8px;border:2px solid #e5e5e5"><table'
        )
        expect(html).toMatch(/\{% if b %\}<tr><td[^>]*><p[^>]*>Inside<\/p><\/td><\/tr>\{% endif %\}/)
        expect(html).toContain('width="500" style')
        expect(html).toContain('<!--[if mso]><table role="presentation" width="500"')
        expect(blockStyleToCanvasCss(null, 'emailSection')).toBe('padding:24px 24px 24px 24px')
        expect(renderEmailText(doc(section))).toBe('{% if a %}{% if b %}Inside{% endif %}\n\nLeft\n\nRight{% endif %}')
    })

    it.each([
        {
            name: 'no body border',
            page: {},
            image: { naturalWidth: 2000 },
            expected: ['width="552" style', 'width:100%'],
        },
        {
            name: 'a body border, which takes room inside the body',
            page: { bodyBorderWidth: 2 },
            image: { naturalWidth: 2000 },
            expected: ['width="548" style'],
        },
        {
            name: 'a height for Outlook and a share of the width on phones once resized',
            page: {},
            image: { naturalWidth: 400, naturalHeight: 200, emailStyle: { width: 200 } },
            expected: ['width="200" height="100"', 'width:36.2%;max-width:200px'],
        },
    ])(
        'caps an image at the space it has and gives it a pixel width for Outlook, with $name',
        ({ page, image, expected }) => {
            const html = renderEmailHtml({
                ...doc({ type: 'emailImage', attrs: { src: 'https://example.com/a.png', alt: 'A "b"', ...image } }),
                attrs: { page },
            })

            for (const part of expected) {
                expect(html).toContain(part)
            }
            expect(html).toContain('alt="A &quot;b&quot;"')
        }
    )

    const setsValue = '{% assign u = secret %}Go'
    it.each<[string, JSONContent]>([
        ['a button', { type: 'emailButton', attrs: { href: '{{ u }}' }, content: [{ type: 'text', text: setsValue }] }],
        [
            'an image',
            { type: 'emailImage', attrs: { src: 'https://example.com/a.png', href: '{{ u }}', alt: setsValue } },
        ],
        [
            'a link',
            {
                type: 'paragraph',
                content: [{ type: 'text', text: setsValue, marks: [{ type: 'link', attrs: { href: '{{ u }}' } }] }],
            },
        ],
    ])('reads the address of %s before its label sets a value', (_name, block) => {
        expect(renderEmailText(doc(block))).toEqual(`{{ u }} ${setsValue}`)
    })

    it('writes plain text with links, buttons and separate lines from an HTML block', () => {
        const text = renderEmailText(
            doc(
                paragraph('Hi'),
                {
                    type: 'emailButton',
                    attrs: { href: 'https://example.com' },
                    content: [{ type: 'text', text: 'Go' }],
                },
                { type: 'emailHtml', attrs: { html: '<table><tr><td>One</td></tr><tr><td>Two</td></tr></table>' } },
                {
                    type: 'emailColumns',
                    content: [
                        {
                            type: 'emailColumn',
                            content: [
                                {
                                    ...paragraph('Paid only'),
                                    attrs: {
                                        emailVisibility: {
                                            condition: { before: '{% if paid %}', after: '{% endif %}' },
                                        },
                                    },
                                },
                            ],
                        },
                    ],
                }
            )
        )

        expect(text).toEqual('Hi\n\nGo: https://example.com\n\nOne\nTwo\n\n{% if paid %}Paid only{% endif %}')
        expect(
            renderEmailText(
                doc({
                    type: 'emailHtml',
                    attrs: {
                        html: '<table>{% if vip %}<tr><td>Private</td></tr>{% endif %}<tr><td>All</td></tr></table>',
                    },
                })
            )
        ).toEqual('{% if vip %}Private\n{% endif %}All')
        expect(
            renderEmailText(
                doc({
                    type: 'emailHtml',
                    attrs: {
                        html: '{% if vip %}<!DOCTYPE html><html><body><p>Private</p></body></html>{% endif %}',
                    },
                })
            )
        ).toEqual('{% if vip %}Private\n{% endif %}')
        expect(
            renderEmailText(
                doc({
                    type: 'emailHtml',
                    attrs: {
                        html: '{% if vip %}<html><head><title>A</title></head><body><p>Private</p></body></html>{% else %}<html><body><p>Public</p></body></html>{% endif %}',
                    },
                })
            )
        ).toEqual('{% if vip %}Private\n{% else %}Public\n{% endif %}')
    })

    it.each([
        {
            name: 'a text link once, after all of its text',
            block: {
                type: 'paragraph',
                content: ['Read ', 'all'].map((text, index) => ({
                    type: 'text',
                    text,
                    marks: [
                        { type: 'link', attrs: { href: '{{ unsubscribe_url }}' } },
                        ...(index ? [{ type: 'bold' }] : []),
                    ],
                })),
            },
            expected: 'Read all ({{ unsubscribe_url }})',
        },
        {
            name: 'an image link in a column',
            block: {
                type: 'emailColumns',
                content: [
                    {
                        type: 'emailColumn',
                        content: [
                            {
                                type: 'emailImage',
                                attrs: { src: 'https://example.com/a.png', alt: 'Shop', href: 'https://example.com' },
                            },
                        ],
                    },
                ],
            },
            expected: 'Shop (https://example.com)',
        },
    ])('writes the address of $name', ({ block, expected }) => {
        expect(renderEmailText(doc(block))).toEqual(expected)
    })

    it('keeps text between Liquid tags in its place, and lets a tag alone on its line sit between rows', () => {
        const paragraph = (text: string): Record<string, any> => ({
            type: 'paragraph',
            content: [{ type: 'text', text }],
        })
        const html = renderEmailHtml({
            type: 'doc',
            content: [
                paragraph('{% if a %}Inline{% endif %}'),
                paragraph('{% for x in y %}'),
                paragraph('Row'),
                paragraph('{% endfor %}'),
            ],
        })
        expect(html).toMatch(/<p [^>]*>\{% if a %\}Inline\{% endif %\}<\/p>/)
        expect(html).toMatch(/<\/tr>\{% for x in y %\}<tr>/)
        expect(withoutLiquidBetweenRows(html)).not.toContain('{% for')
        expect(withoutLiquidBetweenRows(html)).toContain('{% if a %}')
    })

    it('wraps a block only some people see in its condition, hides it by screen size, and changes a button on hover', () => {
        const visible = (emailVisibility: Record<string, any>, block: JSONContent): JSONContent => ({
            ...block,
            attrs: { ...block.attrs, emailVisibility },
        })
        const html = renderEmailHtml(
            doc(
                visible({ condition: { before: '{% if paid %}', after: '{% endif %}' } }, paragraph('Paid only')),
                visible({ hideDesktop: true }, paragraph('Phones only')),
                visible(
                    { hideMobile: true },
                    {
                        type: 'emailButton',
                        attrs: {
                            href: 'https://example.com',
                            emailStyle: { backgroundColor: '#111111', hoverBackgroundColor: '#333333' },
                        },
                        content: [{ type: 'text', text: 'Go' }],
                    }
                )
            )
        )

        expect(html).toMatch(/\{% if paid %\}<tr><td[^>]*><p[^>]*>Paid only<\/p><\/td><\/tr>\{% endif %\}/)
        expect(html).toMatch(
            /<!--\[if !mso\]><!--><tr class="ph-hide-desktop">.*Phones only.*?<\/tr><!--<!\[endif\]-->/
        )
        expect(html).toContain('<tr class="ph-hide-mobile">')
        expect(html).toContain('.ph-hide-desktop { max-height: 0px; overflow: hidden; display: none !important; }')
        expect(html).toContain('.ph-button-1:hover { background-color: #333333 !important; }')
        expect(html).toContain('<td class="ph-button-1"')
        expect(renderEmailHtml(doc(paragraph('Everyone')))).not.toContain('ph-hide')
    })

    it('leaves out a button with no label and adds the preview text and font stylesheet', () => {
        const html = renderEmailHtml({
            type: 'doc',
            attrs: { page: { previewText: 'Peek', fontUrl: 'https://fonts.example.com/a.css' } },
            content: [
                { type: 'emailButton', attrs: { href: 'https://example.com' } },
                { type: 'paragraph', content: [{ type: 'text', text: 'Body' }] },
            ],
        })
        expect(html).not.toContain('https://example.com"')
        expect(html).toContain('>Peek</div>')
        expect(html).toContain('<link rel="stylesheet" href="https://fonts.example.com/a.css"')
    })
})
