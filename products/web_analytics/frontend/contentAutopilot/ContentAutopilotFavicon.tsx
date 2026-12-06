import { useState } from 'react'

import { faviconUrl } from 'scenes/web-analytics/common'

/** A site's favicon at 16px, or a muted square of the same size when the favicon fails to load. */
export const ContentAutopilotFavicon = ({ domain }: { domain: string }): JSX.Element => {
    const [failed, setFailed] = useState(false)
    return failed ? (
        <span className="size-4 shrink-0 rounded-sm bg-muted" aria-hidden />
    ) : (
        <img
            src={faviconUrl(encodeURIComponent(domain))}
            alt=""
            className="size-4 shrink-0 rounded-sm"
            loading="lazy"
            onError={() => setFailed(true)}
        />
    )
}
