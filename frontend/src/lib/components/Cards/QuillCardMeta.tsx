import './CardMeta.scss'

import clsx from 'clsx'

import { CardAction, CardHeader, Text } from '@posthog/quill'

import { InsightColor } from '~/types'

import { QuillCardMoreMenu } from './QuillCardMoreMenu'

export interface QuillCardMetaProps {
    ribbonColor?: InsightColor | null
    topHeading?: JSX.Element | null
    /** A `CardTitle`, optionally followed by a `CardDescription`. */
    content: JSX.Element
    refreshControl?: JSX.Element | null
    headerStatus?: JSX.Element | null
    /** Rows of the "more" menu. No menu is shown without them. */
    menuItems?: JSX.Element | null
    menuTooltip?: string
    onMouseDown?: React.MouseEventHandler<HTMLDivElement>
}

export function QuillCardMeta({
    ribbonColor,
    topHeading,
    content,
    refreshControl,
    headerStatus,
    menuItems,
    menuTooltip = 'More',
    onMouseDown,
}: QuillCardMetaProps): JSX.Element {
    return (
        <div
            className={clsx(
                'CardMeta CardMeta--compact CardMeta--quill',
                headerStatus && 'CardMeta--header-status',
                onMouseDown && 'cursor-grab'
            )}
            onMouseDown={onMouseDown}
        >
            <div className="flex">
                {ribbonColor && ribbonColor !== InsightColor.White && (
                    <div className={clsx('CardMeta__ribbon', ribbonColor)} />
                )}
                {/* Named areas let the description run under the action column; only the heading and title rows share it. */}
                <CardHeader className="min-w-0 flex-1 grid-cols-[minmax(0,1fr)_auto] gap-y-0 py-2 [grid-template-areas:'heading_action'_'title_action'_'desc_desc']">
                    <div className="contents *:data-[slot=card-description]:[grid-area:desc] *:data-[slot=card-title]:[grid-area:title]">
                        {topHeading && (
                            <Text
                                size="xxs"
                                variant="muted"
                                weight="semibold"
                                className="uppercase tracking-wider [grid-area:heading] empty:hidden"
                                render={<div />}
                            >
                                {topHeading}
                            </Text>
                        )}
                        {content}
                    </div>
                    <CardAction className="flex items-center gap-1 [grid-area:action]">
                        {refreshControl}
                        {headerStatus}
                        {menuItems ? <QuillCardMoreMenu items={menuItems} tooltip={menuTooltip} /> : null}
                    </CardAction>
                </CardHeader>
            </div>
            <div className="CardMeta__divider" />
        </div>
    )
}
