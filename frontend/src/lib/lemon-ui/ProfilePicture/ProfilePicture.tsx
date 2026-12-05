import { useValues } from 'kea'
import React from 'react'

import { userLogic } from 'scenes/userLogic'

import { UserBasicApiHedgehogConfig, UserTypeEnumApi } from '~/generated/core/api.schemas'
import { HedgehogConfig, MinimalHedgehogConfig, UserBasicType } from '~/types'

import { ServiceAccountProfilePicture } from './ServiceAccountProfilePicture'
import { UserProfilePicture } from './UserProfilePicture'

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
                <ServiceAccountProfilePicture
                    ref={ref}
                    user={props.user}
                    size={props.size}
                    showName={props.showName}
                    className={props.className}
                    title={props.title}
                />
            )
        }
        return <UserProfilePicture ref={ref} {...props} currentUserEmail={currentUser?.email} />
    }
)
