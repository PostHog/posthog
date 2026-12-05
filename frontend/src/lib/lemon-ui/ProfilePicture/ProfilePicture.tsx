import './ProfilePicture.scss'

import clsx from 'clsx'
import { useValues } from 'kea'
import React, { Suspense, lazy, useEffect, useMemo, useRef, useState } from 'react'

import { HedgehogModeProfile } from 'lib/components/HedgehogMode/HedgehogModeStatic'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { inStorybookTestRunner } from 'lib/utils/dom'
import { gravatarUrl as buildGravatarUrl } from 'lib/utils/gravatar'
import { retryImport } from 'lib/utils/retryImport'
import { fullName } from 'lib/utils/strings'
import { userLogic } from 'scenes/userLogic'

import { UserTypeEnumApi } from '~/generated/core/api.schemas'
import { HedgehogConfig, MinimalHedgehogConfig, UserBasicType } from '~/types'

import { IconRobot } from '../icons'
import { Lettermark, LettermarkColor } from '../Lettermark/Lettermark'
import { serviceAccountHedgehogConfig } from './serviceAccountHedgehog'
import { serviceAccountLogo } from './serviceAccountLogo'

// This file ships on every logged-in page, and quill must load only where a page turns it on.
const QuillProfilePicture = lazy(() =>
    retryImport(() => import('./QuillProfilePicture')).then((m) => ({ default: m.QuillProfilePicture }))
)

export interface ProfilePictureProps {
    user?:
        | (Pick<Partial<UserBasicType>, 'first_name' | 'email' | 'last_name' | 'type'> & {
              hedgehog_config?: MinimalHedgehogConfig | HedgehogConfig
          })
        | null
    name?: string
    size?: 'xs' | 'sm' | 'md' | 'lg' | 'xl' | 'xxl'
    showName?: boolean
    className?: string
    title?: string
    index?: number
    type?: 'person' | 'bot' | 'system'
    /** Change this value to fetch the Gravatar again, bypassing the browser cache. */
    refreshKey?: number
}

export const ProfilePicture = React.forwardRef<HTMLSpanElement, ProfilePictureProps>(function ProfilePicture(
    { user, name, size = 'lg', showName, className, index, title, type = 'person', refreshKey },
    ref
) {
    const { user: currentUser } = useValues(userLogic)
    const [gravatarLoaded, setGravatarLoaded] = useState<boolean | undefined>()
    const imgRef = useRef<HTMLImageElement>(null)
    const quillSurface = useQuillSurface()

    let email = user?.email

    if (user) {
        name = fullName(user)
        email = user.email
    }

    const combinedNameAndEmail = name && email ? `${name} <${email}>` : name || email

    const isServiceAccount = user?.type === UserTypeEnumApi.ServiceAccount
    const logo = useMemo(
        () => (isServiceAccount && !user?.hedgehog_config?.use_as_profile ? serviceAccountLogo(name || '') : null),
        [isServiceAccount, user?.hedgehog_config, name]
    )
    const hedgehogConfig = useMemo(() => {
        if (user?.hedgehog_config?.use_as_profile) {
            return user.hedgehog_config
        }
        if (isServiceAccount && !logo) {
            return serviceAccountHedgehogConfig(user?.email || name || '')
        }
    }, [user?.hedgehog_config, isServiceAccount, logo, user?.email, name])
    const customAvatar = logo ? (
        <span className="flex items-center justify-center w-full h-full rounded-full border bg-surface-primary">
            <img
                src={logo.src}
                alt=""
                className={clsx('w-3/5 h-3/5 object-contain', logo.invertInDark && 'dark:invert')}
            />
        </span>
    ) : hedgehogConfig ? (
        <HedgehogModeProfile config={hedgehogConfig} size="100%" />
    ) : undefined
    const hasCustomAvatar = !!customAvatar

    const gravatarUrl = useMemo(() => {
        if (hasCustomAvatar || inStorybookTestRunner()) {
            return // There are no guarantees on how long it takes to fetch a Gravatar, so we skip this in snapshots
        }
        // Check if Gravatar exists
        const identifier = email || (name?.includes('@') ? name : undefined)
        if (identifier) {
            return buildGravatarUrl(identifier, refreshKey)
        }
    }, [email, hasCustomAvatar, name, refreshKey])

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

    const displayName = currentUser?.email === email ? 'you' : name || email || 'an unknown user'

    if (quillSurface) {
        return (
            <Suspense fallback={null}>
                <QuillProfilePicture
                    ref={ref}
                    nameAndEmail={combinedNameAndEmail}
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

    const pictureComponent = (
        <span className={clsx('ProfilePicture ph-no-capture', size, className)} ref={ref}>
            {customAvatar
                ? customAvatar
                : gravatarLoaded !== true && (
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
})
