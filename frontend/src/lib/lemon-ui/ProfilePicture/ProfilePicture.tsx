import { useValues } from 'kea'
import React, { Suspense } from 'react'

import { lazyWithRetry } from 'lib/utils/retryImport'
import { userLogic } from 'scenes/userLogic'

import { UserBasicApiHedgehogConfig, UserTypeEnumApi } from '~/generated/core/api.schemas'
import { HedgehogConfig, MinimalHedgehogConfig, UserBasicType } from '~/types'

import { UserProfilePicture } from './UserProfilePicture'

// Service accounts are rare, so their logo table and hedgehog generator stay off every page's eager bundle.
const ServiceAccountProfilePicture = lazyWithRetry(() =>
    import('./ServiceAccountProfilePicture').then((m) => ({ default: m.ServiceAccountProfilePicture }))
)

export interface ProfilePictureProps {
    user?:
        | (Pick<Partial<UserBasicType>, 'first_name' | 'email' | 'last_name' | 'type'> & {
              hedgehog_config?: MinimalHedgehogConfig | HedgehogConfig | UserBasicApiHedgehogConfig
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

export const ProfilePicture = React.forwardRef<HTMLSpanElement, ProfilePictureProps>(
    function ProfilePicture(props, ref) {
        const { user: currentUser } = useValues(userLogic)

        if (props.user?.type === UserTypeEnumApi.ServiceAccount) {
            return (
                <Suspense fallback={null}>
                    <ServiceAccountProfilePicture
                        ref={ref}
                        user={props.user}
                        size={props.size}
                        showName={props.showName}
                        className={props.className}
                        title={props.title}
                    />
                </Suspense>
            )
        }
        return <UserProfilePicture ref={ref} {...props} currentUserEmail={currentUser?.email} />
    }
)
