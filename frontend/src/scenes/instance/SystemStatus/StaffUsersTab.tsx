import { useValues } from 'kea'

import { LemonDivider, Link } from '@posthog/lemon-ui'

import { LemonTable, LemonTableColumns } from 'lib/lemon-ui/LemonTable'
import { LemonTag } from 'lib/lemon-ui/LemonTag/LemonTag'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture'
import { isObject } from 'lib/utils/guards'
import { userLogic } from 'scenes/userLogic'

import type { UserApi } from '~/generated/core/api.schemas'

import { staffUsersLogic } from './staffUsersLogic'

export function StaffUsersTab({ adminPortalEnabled }: { adminPortalEnabled?: boolean }): JSX.Element {
    const { user: myself } = useValues(userLogic)
    const { staffUsers, staffUsersLoading } = useValues(staffUsersLogic)

    const columns: LemonTableColumns<UserApi> = [
        {
            key: 'profile_picture',
            render: function ProfilePictureRender(_, user) {
                const config = user.hedgehog_config
                return <ProfilePicture user={{ ...user, hedgehog_config: isObject(config) ? config : null }} />
            },
            width: 32,
        },
        {
            key: 'name',
            title: 'Name',
            dataIndex: 'first_name',
            render: function ProfilePictureRender(_, user) {
                return (
                    <>
                        <span className="ph-no-capture">{user.first_name}</span>
                        {user.uuid === myself?.uuid && <LemonTag className="uppercase ml-1">Me</LemonTag>}
                    </>
                )
            },
        },
        {
            key: 'email',
            title: 'Email',
            dataIndex: 'email',
            render: (_, user) => <span className="ph-no-capture">{user.email}</span>,
        },
    ]

    return (
        <div>
            <h3 className="l3 mt-4">Staff Users</h3>
            <div className="mb-4">
                Users who have permissions to manage instance-wide settings. Staff user permissions are set at the{' '}
                <b>instance-level and are independent of any organization or project permissions.</b>{' '}
                <Link
                    to="https://posthog.com/docs/self-host/configure/instance-settings#staff-users"
                    target="_blank"
                    targetBlankIcon
                >
                    Learn more
                </Link>
                .
            </div>
            <LemonDivider className="mb-4" />
            <div className="mb-4">
                {adminPortalEnabled && (
                    <Link to="/admin/posthog/user/" disableClientSideRouting data-attr="manage-staff-access">
                        Manage staff access in Django admin
                    </Link>
                )}
                {adminPortalEnabled === false && (
                    <span>
                        To manage staff access, protect <code>/admin/</code> with multi-factor authentication. Then set{' '}
                        <code>ADMIN_PORTAL_ENABLED=1</code> on the web service and restart it.
                    </span>
                )}
            </div>
            <LemonTable dataSource={staffUsers} columns={columns} loading={staffUsersLoading} rowKey="uuid" />
        </div>
    )
}
