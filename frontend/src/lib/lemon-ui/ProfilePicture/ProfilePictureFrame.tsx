import './ProfilePicture.scss'

import clsx from 'clsx'
import React, { Suspense } from 'react'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { lazyWithRetry } from 'lib/utils/retryImport'

import type { ProfilePictureProps } from './ProfilePicture'

// ProfilePicture ships on every logged-in page, and quill must load only where a page turns it on.
const QuillProfilePicture = lazyWithRetry(() =>
    import('./QuillProfilePicture').then((m) => ({ default: m.QuillProfilePicture }))
)

export interface ProfilePictureFrameProps extends Pick<
    ProfilePictureProps,
    'size' | 'showName' | 'className' | 'title' | 'type'
> {
    /** The name, with the email when there is one. The quill initial and the name's tooltip use it. */
    nameAndEmail?: string
    /** Shown beside the picture when `showName` is set. */
    displayName: string
    gravatarUrl?: string
    /** Drawn in place of the initial or gravatar. */
    customAvatar?: React.ReactNode
    /** The LemonUI picture when there is no custom avatar. */
    children?: React.ReactNode
}

/** The round frame and the optional name beside it, in LemonUI or quill depending on the surface. */
export const ProfilePictureFrame = React.forwardRef<HTMLSpanElement, ProfilePictureFrameProps>(
    function ProfilePictureFrame(
        {
            size = 'lg',
            showName,
            className,
            title,
            type = 'person',
            nameAndEmail,
            displayName,
            gravatarUrl,
            customAvatar,
            children,
        },
        ref
    ) {
        const quillSurface = useQuillSurface()

        if (quillSurface) {
            return (
                <Suspense fallback={null}>
                    <QuillProfilePicture
                        ref={ref}
                        nameAndEmail={nameAndEmail}
                        gravatarUrl={gravatarUrl}
                        customAvatar={customAvatar}
                        size={size}
                        type={type}
                        title={title}
                        className={className}
                        displayName={showName ? displayName : undefined}
                    />
                </Suspense>
            )
        }

        const picture = (
            <span className={clsx('ProfilePicture ph-no-capture', size, className)} ref={ref}>
                {customAvatar ?? children}
            </span>
        )
        return showName ? (
            <div className="profile-package" title={nameAndEmail}>
                {picture}
                <span className="ph-no-capture profile-name">{displayName}</span>
            </div>
        ) : (
            picture
        )
    }
)
