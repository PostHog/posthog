import { IconLock } from '@posthog/icons'
import { LemonBanner } from '@posthog/lemon-ui'

import { RemoteImagesButton } from 'lib/components/EmailPreview/RemoteImagesButton'
import { useRemoteImagesConsent } from 'lib/components/EmailPreview/useRemoteImagesConsent'

import type { TransactionalEmailLogDetailApi } from 'products/messaging/frontend/generated/api.schemas'

import { getMessageAssetContentUrl } from '../../Workflows/messageAssetsApi'

export function TransactionalEmailRendered({ email }: { email: TransactionalEmailLogDetailApi }): JSX.Element {
    const [loadImages, setLoadImages] = useRemoteImagesConsent(`${email.message_id}:${email.action_id}`)
    if (email.sensitive) {
        return (
            <LemonBanner type="info" icon={<IconLock />}>
                This email is marked sensitive, so PostHog keeps no copy of what it contained.
            </LemonBanner>
        )
    }
    if (!email.action_id) {
        return (
            <LemonBanner type="info">
                {email.status === 'queued'
                    ? "This email hasn't gone out yet, so there's no copy of it."
                    : email.status === 'failed'
                      ? "This email wasn't sent, so there's no copy of it."
                      : 'No copy of this email was kept.'}
            </LemonBanner>
        )
    }
    return (
        <section className="border rounded bg-surface-primary overflow-hidden">
            <dl className="ph-no-capture m-0 px-4 py-3 border-b grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
                <dt className="text-secondary">To</dt>
                <dd className="m-0 truncate">{email.recipient}</dd>
                <dt className="text-secondary">Subject</dt>
                <dd className="m-0 font-semibold truncate">{email.subject || '(no subject)'}</dd>
            </dl>
            <div className="flex justify-end px-4 py-1 border-b">
                <RemoteImagesButton
                    loadRemote={loadImages}
                    onChange={setLoadImages}
                    dataAttr="transactional-email-load-images"
                />
            </div>
            {/* sandbox="" disables scripts so the captured email HTML can't run anything. */}
            <iframe
                title="Rendered email"
                sandbox=""
                src={getMessageAssetContentUrl(email.workflow_id, email.message_id, email.action_id, loadImages)}
                className="w-full h-[70vh] bg-white block ph-no-capture"
            />
        </section>
    )
}
