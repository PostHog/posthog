import './ProfilePicture.scss'

import clsx from 'clsx'
import React, { Suspense } from 'react'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { fullName } from 'lib/utils/strings'

import { LazyHedgehogModeProfile } from './LazyHedgehogModeProfile'
import { LazyQuillProfilePicture } from './LazyQuillProfilePicture'
import type { ProfilePictureProps } from './ProfilePicture'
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
    function ServiceAccountProfilePicture({ user, size = 'lg', showName, className, title }, ref) {
        const quillSurface = useQuillSurface()
        const name = fullName(user)
        const avatar = <ServiceAccountAvatar user={user} name={name} />

        if (quillSurface) {
            return (
                <Suspense fallback={null}>
                    <LazyQuillProfilePicture
                        ref={ref}
                        nameAndEmail={name}
                        gravatarUrl={undefined}
                        customAvatar={avatar}
                        size={size}
                        type="bot"
                        title={title}
                        className={className}
                        displayName={showName ? name : undefined}
                    />
                </Suspense>
            )
        }

        const picture = (
            <span className={clsx('ProfilePicture ph-no-capture', size, className)} title={title} ref={ref}>
                <Suspense fallback={null}>{avatar}</Suspense>
            </span>
        )
        return showName ? (
            <div className="profile-package" title={name}>
                {picture}
                <span className="ph-no-capture profile-name">{name}</span>
            </div>
        ) : (
            picture
        )
    }
)

function ServiceAccountAvatar({ user, name }: { user: ServiceAccountUser; name: string }): JSX.Element {
    if (user.hedgehog_config?.use_as_profile) {
        return <LazyHedgehogModeProfile config={user.hedgehog_config} size="100%" />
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
    return <LazyHedgehogModeProfile config={serviceAccountHedgehogConfig(user.email || name)} size="100%" />
}
