import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { IconPeople } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { dayjs } from 'lib/dayjs'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { groupsAccessLogic } from 'lib/introductions/groupsAccessLogic'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { Link } from 'lib/lemon-ui/Link'
import { QuillSurfaceContext } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { capitalizeFirstLetter } from 'lib/utils/strings'
import { PeopleSceneHeader } from 'scenes/activity/PeopleSceneHeader'
import { SceneExport } from 'scenes/sceneTypes'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { useTodayPeopleTitle } from '~/layout/today/todayPeopleRows'
import { groupsModel } from '~/models/groupsModel'
import { Query } from '~/queries/Query/Query'
import { ProductKey } from '~/queries/schema/schema-general'
import { QueryContext } from '~/queries/types'
import { GroupTypeIndex } from '~/types'

import { FeedbackButton } from 'products/customer_analytics/frontend/components/FeedbackButton'
import { GroupsIntroduction } from 'products/groups/frontend/components/GroupsIntroduction'
import { groupTypeSourceEventsUrl } from 'products/groups/frontend/components/groupTypeSourceEventsUrl'

import { groupsListLogic } from '../logics/groupsListLogic'
import { groupsSceneLogic } from '../logics/groupsSceneLogic'

export const scene: SceneExport = {
    component: GroupsScene,
    logic: groupsSceneLogic,
    productKey: ProductKey.GROUP_ANALYTICS,
}

export function GroupsScene(): JSX.Element {
    const { groupTypeIndex, groupTypeName, groupTypeNamePlural } = useValues(groupsSceneLogic)

    const mountedGroupsListLogic = groupsListLogic({ groupTypeIndex })
    const { query, queryWasModified } = useValues(mountedGroupsListLogic)
    const { setQuery } = useActions(mountedGroupsListLogic)

    const { shouldShowGroupsIntroduction } = useValues(groupsAccessLogic)
    const { aggregationLabel, groupTypes } = useValues(groupsModel)
    const { baseCurrency } = useValues(teamLogic)
    const hasCustomerAnalyticsEnabled = useFeatureFlag('CUSTOMER_ANALYTICS')
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const groupTitle = useTodayPeopleTitle('group')

    if (groupTypeIndex === undefined) {
        throw new Error('groupTypeIndex is undefined')
    }

    const groupType = groupTypes.get(groupTypeIndex as GroupTypeIndex)

    if (shouldShowGroupsIntroduction) {
        return (
            <SceneContent>
                <PeopleSceneHeader
                    activeKey={`groups-${groupTypeIndex}`}
                    name="Groups"
                    description="Associate events with a group or entity - such as a company, community, or project. Analyze these events as if they were sent by that entity itself. Great for B2B, marketplaces, and more."
                    resourceType={{
                        type: groupTypeName,
                        forceIcon: <IconPeople />,
                    }}
                />
                <GroupsIntroduction />
            </SceneContent>
        )
    }

    let columns = {
        group_name: {
            title: groupTypeName,
        },
    } as QueryContext['columns']

    return (
        <SceneContent>
            <PeopleSceneHeader
                activeKey={`groups-${groupTypeIndex}`}
                name={capitalizeFirstLetter(groupTypeNamePlural)}
                description={
                    groupType
                        ? `A catalog of all ${groupTypeNamePlural} for this project. PostHog created this group type automatically${
                              groupType.created_at ? ` on ${dayjs(groupType.created_at).format('MMM D, YYYY')},` : ''
                          } when an event first referenced "${groupType.group_type}". [View the source events](${groupTypeSourceEventsUrl(
                              groupType
                          )}) or [learn how groups are created](https://posthog.com/docs/product-analytics/group-analytics#how-to-create-groups).`
                        : `A catalog of all ${groupTypeNamePlural} for this project`
                }
                markdown
                resourceType={groupTitle?.resourceType ?? { type: 'cohort' }}
                actions={
                    <>
                        <FeedbackButton id="customer-analytics-groups-list-feedback-button" />
                        {hasCustomerAnalyticsEnabled &&
                            (todayRailNav ? (
                                <Button
                                    variant="primary"
                                    data-attr={`new-group-${groupTypeIndex}`}
                                    onClick={() => router.actions.push(urls.group(groupTypeIndex, 'new', false))}
                                >
                                    New {aggregationLabel(groupTypeIndex).singular}
                                </Button>
                            ) : (
                                <LemonButton
                                    type="primary"
                                    size="small"
                                    data-attr={`new-group-${groupTypeIndex}`}
                                    onClick={() => router.actions.push(urls.group(groupTypeIndex, 'new', false))}
                                >
                                    New {aggregationLabel(groupTypeIndex).singular}
                                </LemonButton>
                            ))}
                    </>
                }
            />

            <QuillSurfaceContext.Provider value={todayRailNav}>
                <Query
                    uniqueKey="groups-query"
                    attachTo={groupsSceneLogic()}
                    query={{ ...query, showCount: true, showTableViews: true }}
                    setQuery={setQuery}
                    context={{
                        refresh: 'blocking',
                        emptyStateHeading: queryWasModified
                            ? `No ${groupTypeNamePlural} found`
                            : `No ${groupTypeNamePlural} exist because none have been identified`,
                        emptyStateDetail: queryWasModified ? (
                            'Try changing the date range or property filters.'
                        ) : (
                            <>
                                Go to the{' '}
                                <Link to="https://posthog.com/docs/product-analytics/group-analytics#how-to-create-groups">
                                    group analytics docs
                                </Link>{' '}
                                to learn what needs to be done
                            </>
                        ),
                        columns,
                        groupTypeLabel: groupTypeNamePlural,
                        baseCurrency,
                    }}
                    dataAttr="groups-table"
                />
            </QuillSurfaceContext.Provider>
        </SceneContent>
    )
}
