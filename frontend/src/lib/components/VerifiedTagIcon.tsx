import { IconBadge } from '@posthog/icons'

export const VERIFIED_TAG_DESCRIPTION = 'Verified tag'

export function VerifiedTagIcon({ quill = false }: { quill?: boolean }): JSX.Element {
    return (
        <span className="inline-flex shrink-0">
            <IconBadge className={quill ? 'text-success-foreground' : 'text-success'} aria-hidden />
            <span className="sr-only">{VERIFIED_TAG_DESCRIPTION}</span>
        </span>
    )
}
