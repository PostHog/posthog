import './ProfilePicture.scss'

import clsx from 'clsx'
import React, { Suspense, useEffect, useMemo, useRef, useState } from 'react'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { inStorybookTestRunner } from 'lib/utils/dom'
import { gravatarUrl as buildGravatarUrl } from 'lib/utils/gravatar'
import { fullName } from 'lib/utils/strings'

import { IconRobot } from '../icons'
import { Lettermark, LettermarkColor } from '../Lettermark/Lettermark'
import { LazyHedgehogModeProfile } from './LazyHedgehogModeProfile'
import { LazyQuillProfilePicture } from './LazyQuillProfilePicture'
import type { ProfilePictureProps } from './ProfilePicture'

export interface UserProfilePictureProps extends ProfilePictureProps {
    /** The signed-in user's email. A picture of that user is named "you". */
    currentUserEmail?: string
}

/** A person's Gravatar, their hedgehog when they use it as their picture, or their initial. */
export const UserProfilePicture = React.forwardRef<HTMLSpanElement, UserProfilePictureProps>(
    function UserProfilePicture(
        { user, name, size = 'lg', showName, className, index, title, type = 'person', refreshKey, currentUserEmail },
        ref
    ) {
        const [gravatarLoaded, setGravatarLoaded] = useState<boolean | undefined>()
        const imgRef = useRef<HTMLImageElement>(null)
        const quillSurface = useQuillSurface()

        let email = user?.email

        if (user) {
            name = fullName(user)
            email = user.email
        }

        const combinedNameAndEmail = name && email ? `${name} <${email}>` : name || email

        const hedgehogProfile = !!user?.hedgehog_config?.use_as_profile

        const gravatarUrl = useMemo(() => {
            if (hedgehogProfile || inStorybookTestRunner()) {
                return // There are no guarantees on how long it takes to fetch a Gravatar, so we skip this in snapshots
            }
            // Check if Gravatar exists
            const identifier = email || (name?.includes('@') ? name : undefined)
            if (identifier) {
                return buildGravatarUrl(identifier, refreshKey)
            }
        }, [email, hedgehogProfile, name, refreshKey])

        useEffect(() => {
            const controller = new AbortController()
            const img = imgRef.current
            if (img) {
                // Check if already loaded before attaching listeners
                if (img.complete) {
                    if (img.naturalHeight !== 0) {
                        setGravatarLoaded(true)
                    } else {
                        setGravatarLoaded(false)
                    }
                }
                const onLoad = (): void => setGravatarLoaded(true)
                const onError = (): void => setGravatarLoaded(false)
                img.addEventListener('load', onLoad, { signal: controller.signal })
                img.addEventListener('error', onError, { signal: controller.signal })
            }
            return () => {
                controller.abort()
            }
        }, [gravatarUrl])

        const displayName = currentUserEmail && currentUserEmail === email ? 'you' : name || email || 'an unknown user'

        if (quillSurface) {
            return (
                <Suspense fallback={null}>
                    <LazyQuillProfilePicture
                        ref={ref}
                        nameAndEmail={combinedNameAndEmail}
                        gravatarUrl={gravatarUrl}
                        customAvatar={
                            hedgehogProfile && user.hedgehog_config ? (
                                <LazyHedgehogModeProfile config={user.hedgehog_config} size="100%" />
                            ) : undefined
                        }
                        size={size}
                        type={type}
                        title={title}
                        className={className}
                        displayName={showName ? displayName : undefined}
                    />
                </Suspense>
            )
        }

        const pictureComponent = (
            <span className={clsx('ProfilePicture ph-no-capture', size, className)} ref={ref}>
                {hedgehogProfile && user.hedgehog_config ? (
                    <Suspense fallback={null}>
                        <LazyHedgehogModeProfile config={user.hedgehog_config} size="100%" />
                    </Suspense>
                ) : (
                    gravatarLoaded !== true && (
                        <>
                            {type === 'bot' ? (
                                <IconRobot className="p-0.5" />
                            ) : (
                                <Lettermark
                                    name={combinedNameAndEmail}
                                    index={index}
                                    rounded
                                    color={type === 'system' ? LettermarkColor.Gray : undefined}
                                />
                            )}
                        </>
                    )
                )}
                {gravatarUrl && gravatarLoaded !== false ? (
                    <img
                        ref={imgRef}
                        className="absolute top-0 left-0 w-full h-full rounded-full"
                        src={gravatarUrl}
                        loading="lazy"
                        title={title || `This is the Gravatar for ${combinedNameAndEmail}`}
                        alt=""
                    />
                ) : null}
            </span>
        )

        return !showName ? (
            pictureComponent
        ) : (
            <div className="profile-package" title={combinedNameAndEmail}>
                {pictureComponent}
                <span className="ph-no-capture profile-name">{displayName}</span>
            </div>
        )
    }
)
