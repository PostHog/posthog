import { useState } from 'react'

/**
 * Whether an email preview may load remote images. The choice holds for one rendered email only: a different
 * person filled in, or any edit to the email, can put new values in its image links, so images block again until
 * the viewer asks.
 */
export function useRemoteImagesConsent(renderedHtml: string): [boolean, (loadRemote: boolean) => void] {
    const [allowedFor, setAllowedFor] = useState<string | null>(null)
    return [allowedFor === renderedHtml, (loadRemote) => setAllowedFor(loadRemote ? renderedHtml : null)]
}
