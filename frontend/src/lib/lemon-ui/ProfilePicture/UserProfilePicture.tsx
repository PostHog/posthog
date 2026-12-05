import React, { useEffect, useMemo, useRef, useState } from 'react'

import { inStorybookTestRunner } from 'lib/utils/dom'
import { gravatarUrl as buildGravatarUrl } from 'lib/utils/gravatar'
import { fullName } from 'lib/utils/strings'

import { IconRobot } from '../icons'
import { Lettermark, LettermarkColor } from '../Lettermark/Lettermark'
import { ProfileHedgehog } from './ProfileHedgehog'
import { profileHedgehogConfig } from './profileHedgehogConfig'
import type { ProfilePictureProps } from './ProfilePicture'
import { ProfilePictureFrame } from './ProfilePictureFrame'

export interface UserProfilePictureProps extends ProfilePictureProps {
    /** The signed-in user's email. A picture of that user is named "you". */
    currentUserEmail?: string
}

/** A person's Gravatar, their hedgehog when they use it as their picture, or their initial. */
export const UserProfilePicture = React.forwardRef<HTMLSpanElement, UserProfilePictureProps>(
    function UserProfilePicture(
        { user, name, size, showName, className, index, title, type = 'person', refreshKey, currentUserEmail },
        ref
    ) {
        const [gravatarLoaded, setGravatarLoaded] = useState<boolean | undefined>()
        const imgRef = useRef<HTMLImageElement>(null)

        let email = user?.email

        if (user) {
            name = fullName(user)
            email = user.email
        }

        const combinedNameAndEmail = name && email ? `${name} <${email}>` : name || email
        const hedgehogConfig = profileHedgehogConfig(user)

        const gravatarUrl = useMemo(() => {
            if (hedgehogConfig || inStorybookTestRunner()) {
                return // There are no guarantees on how long it takes to fetch a Gravatar, so we skip this in snapshots
            }
            // Check if Gravatar exists
            const identifier = email || (name?.includes('@') ? name : undefined)
            if (identifier) {
                return buildGravatarUrl(identifier, refreshKey)
            }
        }, [email, hedgehogConfig, name, refreshKey])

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

        return (
            <ProfilePictureFrame
                ref={ref}
                size={size}
                showName={showName}
                className={className}
                title={title}
                type={type}
                nameAndEmail={combinedNameAndEmail}
                displayName={
                    currentUserEmail && currentUserEmail === email ? 'you' : name || email || 'an unknown user'
                }
                gravatarUrl={gravatarUrl}
                customAvatar={hedgehogConfig ? <ProfileHedgehog config={hedgehogConfig} /> : undefined}
            >
                {gravatarLoaded !== true &&
                    (type === 'bot' ? (
                        <IconRobot className="p-0.5" />
                    ) : (
                        <Lettermark
                            name={combinedNameAndEmail}
                            index={index}
                            rounded
                            color={type === 'system' ? LettermarkColor.Gray : undefined}
                        />
                    ))}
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
            </ProfilePictureFrame>
        )
    }
)
