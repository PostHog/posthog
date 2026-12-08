// Gmail mobile web drops <style>, so only inline CSS can stop a column's desktop min-width overflowing the screen.
const UNLAYER_COLUMN =
    /(<div class="u-col u-col-(\d{1,3})(?:p(\d{1,2}))?" style=")max-width: 320px;min-width: (\d+(?:\.\d+)?)px;/g

export const makeUnlayerColumnsFluid = (html: string): string =>
    html.replace(
        UNLAYER_COLUMN,
        (_match, opening: string, share: string, shareFraction: string | undefined, desktopWidth: string) =>
            `${opening}width: ${share}${shareFraction ? `.${shareFraction}` : ''}%;max-width: ${desktopWidth}px;`
    )
