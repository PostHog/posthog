import clsx from 'clsx'
import React from 'react'

import { fullName } from 'lib/utils/strings'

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
 * A service account's picture: the hedgehog an admin picked for it, else the logo of the tool it is named
 * after, else a robot hedgehog generated from its address. It never looks up a Gravatar, because nothing
 * receives mail at a service account's generated address.
 */
export const ServiceAccountProfilePicture = React.forwardRef<HTMLSpanElement, ServiceAccountProfilePictureProps>(
    function ServiceAccountProfilePicture({ user, ...frameProps }, ref) {
        const name = fullName(user)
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
