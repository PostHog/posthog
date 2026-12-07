import { IconImage } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

/** Switches an email preview between blocking and loading images hosted on other sites. */
export function RemoteImagesButton({
    loadRemote,
    onChange,
    dataAttr,
}: {
    loadRemote: boolean
    onChange: (loadRemote: boolean) => void
    dataAttr: string
}): JSX.Element {
    return (
        <LemonButton
            size="xsmall"
            type="secondary"
            icon={<IconImage />}
            onClick={() => onChange(!loadRemote)}
            tooltip={
                loadRemote
                    ? undefined
                    : "Images hosted on other sites stay blocked until you load them, so opening a preview doesn't send anything to those sites."
            }
            data-attr={dataAttr}
        >
            {loadRemote ? 'Block images' : 'Load images'}
        </LemonButton>
    )
}
