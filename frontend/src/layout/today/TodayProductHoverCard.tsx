import { IconExternal } from '@posthog/icons'
import { Button, ItemSeparator, Text } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { NavProductIcon } from '~/layout/panel-layout/navbar/tabs/NavProductIcon'

import { TodayHoverCardHeader } from './TodayHoverCardHeader'
import { TodayExplainerPreview, TodayProductPreview } from './todayPreviewCards'

export function TodayProductHoverCard({
    preview,
    onAction,
}: {
    preview: TodayProductPreview | TodayExplainerPreview
    onAction: () => void
}): JSX.Element {
    return (
        <div className="flex flex-col" data-attr="today-product-hover-card">
            <TodayHoverCardHeader
                icon={
                    <span
                        className="TodayIconBadge flex size-4 shrink-0 items-center justify-center group/colorful-product-icons colorful-product-icons-true [&_svg]:size-4"
                        aria-hidden
                    >
                        {preview.kind === 'product' ? <NavProductIcon item={preview.product} /> : preview.icon}
                    </span>
                }
                title={preview.label}
                description={preview.description}
            >
                {preview.example && (
                    <div className="flex flex-col gap-0.5">
                        <Text size="xs" variant="muted" className="font-semibold">
                            For example
                        </Text>
                        <Text size="xs" variant="muted">
                            {preview.example}
                        </Text>
                    </div>
                )}
            </TodayHoverCardHeader>
            {preview.docsHref && (
                <>
                    <ItemSeparator className="my-0" />
                    <div className="flex flex-col p-1">
                        <Button
                            left
                            className="w-full"
                            render={<LinkPrimitive to={preview.docsHref} target="_blank" />}
                            onClick={onAction}
                            data-attr="today-product-card-docs"
                        >
                            <IconExternal />
                            Read the docs
                        </Button>
                    </div>
                </>
            )}
        </div>
    )
}
