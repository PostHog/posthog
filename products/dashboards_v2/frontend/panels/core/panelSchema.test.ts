import { ACCENT_COLORS } from './accentColors'
import { tileAppearanceSchema } from './panelSchema'

describe('tileAppearanceSchema backgroundColor', () => {
    it.each([
        ['an accent name', 'blue', true],
        ['an accent theme color', ACCENT_COLORS.red.css, true],
        ['a hex code', '#1d4aff', true],
        ['no background', 'transparent', true],
        ['a closing paren that leaves the mix', 'red 8%, url(https://example.com/x)) , blue', false],
        ['a color function', 'rgb(0 0 0)', false],
        ['a short hex code', '#fff', false],
        ['an empty string', '', false],
    ])('%s is accepted: %s', (_name, backgroundColor, accepted) => {
        expect(tileAppearanceSchema.safeParse({ backgroundColor }).success).toEqual(accepted)
    })
})
