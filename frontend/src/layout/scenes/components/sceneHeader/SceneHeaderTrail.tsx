import { ReactNode } from 'react'

import { Button, cn } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { QuillSceneStaticName } from '../QuillSceneStaticName'

export interface SceneHeaderTrailParent {
    name: ReactNode
    path?: string
}

export interface SceneHeaderTrailCurrent {
    name: ReactNode
    description?: ReactNode
    copyable?: boolean
}

export interface SceneHeaderTrailProps {
    /** A crumb before the parent, such as the hidden sidebar's pane. It must render as a link-sized button. */
    lead?: ReactNode
    parent?: SceneHeaderTrailParent
    icon?: ReactNode
    iconLeadsName?: boolean
    /** The scene itself as the last crumb, for a name nobody can rename. Without it, an editable name follows the trail. */
    current?: SceneHeaderTrailCurrent
    /** The caret after the parent crumb. */
    parentMenu?: ReactNode
    /** The caret after a static scene name. */
    currentMenu?: ReactNode
}

// Every offset in the trail lives here. Each one cancels padding so the gaps read evenly and nothing moves when the
// trail changes shape: link buttons and the current crumb pad 8px, and `QuillSceneName`'s box pads its text by 7px
// (6px plus a 1px border).
const SLASH = 'flex shrink-0 items-center text-subtle-foreground'
const SLASH_AFTER_LINK = cn(SLASH, 'me-1')
const SLASH_BEFORE_NAME = cn(SLASH, '-ms-1 -me-[3px]')
const TITLE_ICON = '-me-1.5 flex size-4 shrink-0 items-center justify-center text-sm [&_svg]:size-4'
const LINK_ICON = '-me-[3px] flex size-4 shrink-0 items-center justify-center [&_svg]:size-4'
// Matches the link button's box, so a static parent sits where a link parent would.
const STATIC_PARENT =
    '-ms-2 inline-flex h-7 min-w-0 max-w-48 shrink-0 items-center gap-2 px-2 text-[length:var(--text-ui,0.8125rem)] font-medium text-muted-foreground'
const FOLDED_CRUMB_TEXT = '@max-4xl/main-content:sr-only'

function Slash({ className }: { className: string }): JSX.Element {
    return (
        <li role="presentation" aria-hidden className={className}>
            /
        </li>
    )
}

/**
 * The breadcrumb at the start of a scene header: an optional lead crumb, the parent, then the scene. An editable scene
 * name sits outside the trail, right after it, because it is a form field and not a crumb.
 */
export function SceneHeaderTrail({
    lead,
    parent,
    icon,
    iconLeadsName,
    current,
    parentMenu,
    currentMenu,
}: SceneHeaderTrailProps): JSX.Element | null {
    const parentIcon = parent && !iconLeadsName ? icon : undefined
    const nameIcon = parentIcon ? undefined : icon
    if (!lead && !parent && !nameIcon && !current) {
        return null
    }
    return (
        // With a static name as its last crumb, the trail shrinks so that name truncates before the actions leave the
        // row. Without one, the editable name after the trail does the shrinking.
        <nav aria-label="Breadcrumb" className={cn('flex min-w-0 items-center', !current && 'shrink-0')}>
            <ol className="m-0 flex min-w-0 list-none items-center p-0">
                {lead && (
                    <>
                        <li className="flex shrink-0 items-center">{lead}</li>
                        {/* The lead drops to an icon with the other crumbs, and a slash after a bare icon reads as noise. */}
                        <Slash className={cn(SLASH_AFTER_LINK, '@max-4xl/main-content:hidden')} />
                    </>
                )}
                {parent && (
                    <>
                        <li className="flex min-w-0 shrink-0 items-center">
                            {parent.path ? (
                                <Button
                                    className="-ms-2 shrink-0 pe-1 text-muted-foreground"
                                    render={<LinkPrimitive to={parent.path} />}
                                    data-attr="scene-title-breadcrumb-back"
                                >
                                    {parentIcon && (
                                        <span className={LINK_ICON} aria-hidden>
                                            {parentIcon}
                                        </span>
                                    )}
                                    <span className={parentIcon ? FOLDED_CRUMB_TEXT : 'max-w-48 truncate'}>
                                        {parent.name}
                                    </span>
                                </Button>
                            ) : (
                                <span className={STATIC_PARENT}>
                                    {parentIcon && (
                                        <span className={LINK_ICON} aria-hidden>
                                            {parentIcon}
                                        </span>
                                    )}
                                    <span className="truncate">{parent.name}</span>
                                </span>
                            )}
                            {parentMenu}
                        </li>
                        <Slash className={current ? SLASH_AFTER_LINK : SLASH_BEFORE_NAME} />
                    </>
                )}
                {nameIcon && !current && (
                    <li role="presentation" aria-hidden className={TITLE_ICON}>
                        {nameIcon}
                    </li>
                )}
                {current && (
                    <li aria-current="page" className="flex min-w-0 items-center">
                        <QuillSceneStaticName
                            name={current.name}
                            icon={nameIcon}
                            description={current.description}
                            copyable={current.copyable}
                            className="-ms-2 max-w-60 pe-1 font-medium"
                        />
                        {currentMenu}
                    </li>
                )}
            </ol>
        </nav>
    )
}
