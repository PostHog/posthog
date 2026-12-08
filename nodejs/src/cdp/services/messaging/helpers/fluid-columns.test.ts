import { makeUnlayerColumnsFluid } from './fluid-columns'

const column = (share: string, desktopWidth: number): string =>
    `<div class="u-col u-col-${share}" style="max-width: 320px;min-width: ${desktopWidth}px;display: table-cell;vertical-align: top;"><p>Hi</p></div>`
const fluidColumn = (width: string, desktopWidth: number): string =>
    `<div class="u-col u-col-${width.replace('.', 'p').replace('%', '')}" style="width: ${width};max-width: ${desktopWidth}px;display: table-cell;vertical-align: top;"><p>Hi</p></div>`

describe('makeUnlayerColumnsFluid', () => {
    it.each([
        { case: 'a full-width column', html: column('100', 560), expected: fluidColumn('100%', 560) },
        {
            case: 'a row of two columns',
            html: column('50', 250) + column('50', 250),
            expected: fluidColumn('50%', 250) + fluidColumn('50%', 250),
        },
        {
            case: 'a row of three columns',
            html: column('33p33', 166) + column('33p33', 166) + column('33p33', 166),
            expected: fluidColumn('33.33%', 166) + fluidColumn('33.33%', 166) + fluidColumn('33.33%', 166),
        },
        {
            case: 'a row of three columns with fractional desktop widths',
            html: column('33p33', 166.67) + column('33p33', 166.67) + column('33p33', 166.66),
            expected: fluidColumn('33.33%', 166.67) + fluidColumn('33.33%', 166.67) + fluidColumn('33.33%', 166.66),
        },
    ])('gives $case a width from its share of the row', ({ html, expected }) => {
        expect(makeUnlayerColumnsFluid(`<body>${html}</body>`)).toBe(`<body>${expected}</body>`)
    })

    it.each([
        { case: 'HTML without Unlayer columns', html: '<div style="max-width: 320px;min-width: 560px;">Hi</div>' },
        { case: 'a column whose style someone edited', html: column('100', 560).replace('320px', '300px') },
    ])('keeps $case as it is', ({ html }) => {
        expect(makeUnlayerColumnsFluid(html)).toBe(html)
    })

    it('never makes the HTML longer, so the SES size bound still holds', () => {
        const html = column('100', 99999) + column('33p33', 1)

        expect(makeUnlayerColumnsFluid(html).length).toBeLessThan(html.length)
    })
})
