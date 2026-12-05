import clsx from 'clsx'
import React from 'react'

import { ProfileHedgehog } from './ProfileHedgehog'
import { profileHedgehogConfig } from './profileHedgehogConfig'
import type { ProfilePictureProps } from './ProfilePicture'
import { ProfilePictureFrame } from './ProfilePictureFrame'
import { serviceAccountHedgehogConfig } from './serviceAccountHedgehog'
import { serviceAccountLogo } from './serviceAccountLogo'

type ServiceAccountUser = NonNullable<ProfilePictureProps['user']>

export interface ServiceAccountProfilePictureProps extends Pick<
    ProfilePictureProps,
    'size' | 'showName' | 'className' | 'title'
> {
    user: ServiceAccountUser
}

/**
 * The hedgehog an admin picked, else the logo of the tool the account is named after, else a generated robot
 * hedgehog. Never a Gravatar, because nothing receives mail at a service account's generated address.
 */
export const ServiceAccountProfilePicture = React.forwardRef<HTMLSpanElement, ServiceAccountProfilePictureProps>(
    function ServiceAccountProfilePicture({ user, ...frameProps }, ref) {
        // Only the name admins see picks the logo, so an edit to a field they never see cannot change it.
        const name = user.first_name || user.email || ''
        return (
            <ProfilePictureFrame
                ref={ref}
                {...frameProps}
                nameAndEmail={name}
                displayName={name}
                customAvatar={<ServiceAccountAvatar user={user} name={name} />}
            />
        )
    }
)

function ServiceAccountAvatar({ user, name }: { user: ServiceAccountUser; name: string }): JSX.Element {
    const chosenHedgehog = profileHedgehogConfig(user)
    if (chosenHedgehog) {
        return <ProfileHedgehog config={chosenHedgehog} />
    }
    const logo = serviceAccountLogo(name)
    if (logo?.tile) {
        return <img src={logo.src} alt="" className="w-full h-full rounded-full object-cover" />
    }
    if (logo) {
        return (
            <span className="flex items-center justify-center w-full h-full rounded-full border bg-surface-primary">
                <img
                    src={logo.src}
                    alt=""
                    // hue-rotate after invert keeps a colored part of the mark close to its own color.
                    className={clsx(
                        'w-3/5 h-3/5 object-contain',
                        logo.invertInDark && 'dark:invert dark:hue-rotate-180'
                    )}
                />
            </span>
        )
    }
    return <ProfileHedgehog config={serviceAccountHedgehogConfig(user.email || name)} />
}
