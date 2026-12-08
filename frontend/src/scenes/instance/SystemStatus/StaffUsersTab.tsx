import { useValues } from 'kea'

import { LemonDivider, Link } from '@posthog/lemon-ui'

import { LemonTable, LemonTableColumns } from 'lib/lemon-ui/LemonTable'
import { LemonTag } from 'lib/lemon-ui/LemonTag/LemonTag'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture'
import { userLogic } from 'scenes/userLogic'

import { UserBasicApi } from '~/generated/core/api.schemas'

import { staffUsersLogic } from './staffUsersLogic'

export function StaffUsersTab(): JSX.Element {
    const { user: myself } = useValues(userLogic)
    const { staffUsers, staffUsersLoading } = useValues(staffUsersLogic)

    const columns: LemonTableColumns<UserBasicApi> = [
        {
            key: 'profile_picture',
            render: function ProfilePictureRender(_, user) {
                return <ProfilePicture user={user} />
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
                <Link to="/admin/posthog/user/" disableClientSideRouting data-attr="manage-staff-access">
                    Manage staff access in Django admin
                </Link>
            </div>
            <LemonTable dataSource={staffUsers} columns={columns} loading={staffUsersLoading} rowKey="uuid" />
        </div>
    )
}
