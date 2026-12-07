// Unlayer gives each column an inline min-width of its desktop width, and only a media query in <style> lets it
// shrink. Gmail mobile web removes <style>, so the email keeps its desktop width and the screen cuts off its right side.
const UNLAYER_COLUMN =
    /(<div class="u-col u-col-(\d{1,3})(?:p(\d{1,2}))?" style=")max-width: 320px;min-width: (\d+)px;/g

// A width from the column's share of the row (u-col-50 is 50%, u-col-33p33 is 33.33%) lets the column shrink
// without the media query. Clients that keep <style> render the same, because the media query sets the width.
export const makeUnlayerColumnsFluid = (html: string): string =>
    html.replace(
        UNLAYER_COLUMN,
        (_match, opening: string, share: string, shareFraction: string | undefined, desktopWidth: string) =>
            `${opening}width: ${share}${shareFraction ? `.${shareFraction}` : ''}%;max-width: ${desktopWidth}px;`
    )
