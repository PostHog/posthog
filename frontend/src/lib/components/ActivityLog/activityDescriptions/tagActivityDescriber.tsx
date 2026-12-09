import {
    ActivityLogItem,
    ActivityLogUserName,
    HumanizedChange,
    activityLogSummary,
    defaultDescriber,
} from 'lib/components/ActivityLog/humanizeActivity'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'
import { getDisplayNameFromEntityFilter } from 'lib/insights/entityFilterNames'
import { Link } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { getFilterLabel } from '~/taxonomy/helpers'

const nameOrId = (name?: string | null, id?: string | null): string => {
    if (name) {
        return name.length > 50 ? name.slice(0, 50) + '...' : name
    }
    return id ? `Tag ${id}` : 'Unnamed tag'
}

const getRelatedObjectDescription = (context: any, preposition?: 'to' | 'from'): JSX.Element | null => {
    if (!context || !context.related_object_type || !context.related_object_id) {
        return null
    }

    const objectType = context.related_object_type
    const objectTypeDisplayName = objectType === 'hog_flow' ? 'workflow' : objectType.replace(/_/g, ' ')
    const objectId = context.related_object_id
    let objectName = context.related_object_name || `${objectType} ${objectId}`

    const getDisplayName = (): string => {
        if (objectType === 'event_definition') {
            return getDisplayNameFromEntityFilter({ name: objectName }, false) || objectName
        }
        if (objectType === 'property_definition') {
            return getFilterLabel(objectName, TaxonomicFilterGroupType.EventProperties)
        }
        return objectName
    }

    const displayName = getDisplayName()

    const getObjectLink = (): JSX.Element => {
        switch (objectType) {
            case 'dashboard':
                return (
                    <Link to={urls.dashboard(objectId)}>
                        <strong>{displayName}</strong>
                    </Link>
                )
            case 'insight':
                return (
                    <Link to={urls.insightView(objectId)}>
                        <strong>{displayName}</strong>
                    </Link>
                )
            case 'action':
                return (
                    <Link to={urls.action(objectId)}>
                        <strong>{displayName}</strong>
                    </Link>
                )
            case 'feature_flag':
                return (
                    <Link to={urls.featureFlag(objectId)}>
                        <strong>{displayName}</strong>
                    </Link>
                )
            case 'event_definition':
                return (
                    <Link to={urls.eventDefinition(objectId)}>
                        <strong>{displayName}</strong>
                    </Link>
                )
            case 'property_definition':
                return (
                    <Link to={urls.propertyDefinition(objectId)}>
                        <strong>{displayName}</strong>
                    </Link>
                )
            case 'experiment_saved_metric':
                return (
                    <Link to={urls.experimentsSharedMetric(objectId)}>
                        <strong>{displayName}</strong>
                    </Link>
                )
            case 'hog_flow':
                return (
                    <Link to={urls.workflow(objectId, 'workflow')}>
                        <strong>{displayName}</strong>
                    </Link>
                )
            default:
                return <strong>{displayName}</strong>
        }
    }

    return (
        <>
            {preposition && `${preposition} `}
            {objectTypeDisplayName} {getObjectLink()}
        </>
    )
}

export function tagActivityDescriber(logItem: ActivityLogItem, asNotification?: boolean): HumanizedChange {
    if (logItem.scope === 'TaggedItem') {
        return taggedItemActivityDescriber(logItem, asNotification)
    }

    if (logItem.activity === 'merged') {
        const source = nameOrId(logItem.detail?.context?.source_name, logItem.item_id)
        const target = nameOrId(logItem.detail?.context?.target_name, logItem.detail?.context?.target_id)
        return {
            summary: activityLogSummary(
                logItem,
                <>
                    Merged tag <strong>{source}</strong> into
                </>,
                target
            ),
            description: (
                <>
                    <ActivityLogUserName logItem={logItem} /> merged tag <strong>{source}</strong> into{' '}
                    <strong>{target}</strong>
                </>
            ),
        }
    }

    if (logItem.activity == 'created') {
        return {
            summary: activityLogSummary(logItem, 'Created the tag', nameOrId(logItem?.detail?.name, logItem?.item_id)),
            description: (
                <>
                    <ActivityLogUserName logItem={logItem} /> created the tag{' '}
                    <strong>{nameOrId(logItem?.detail?.name, logItem?.item_id)}</strong>
                </>
            ),
        }
    }

    if (logItem.activity == 'deleted') {
        return {
            summary: activityLogSummary(logItem, 'Deleted the tag', nameOrId(logItem?.detail?.name, logItem?.item_id)),
            description: (
                <>
                    <ActivityLogUserName logItem={logItem} /> deleted the tag{' '}
                    <strong>{nameOrId(logItem?.detail?.name, logItem?.item_id)}</strong>
                </>
            ),
        }
    }

    if (logItem.activity == 'updated') {
        const operation = logItem.detail?.context?.operation
        const name = nameOrId(logItem.detail?.name, logItem.item_id)
        if (operation === 'verify' || operation === 'unverify') {
            return {
                summary: activityLogSummary(
                    logItem,
                    operation === 'verify' ? 'Verified the tag' : 'Unverified the tag',
                    name
                ),
                description: (
                    <>
                        <ActivityLogUserName logItem={logItem} /> {operation === 'verify' ? 'verified' : 'unverified'}{' '}
                        the tag <strong>{name}</strong>
                    </>
                ),
            }
        }
        return {
            summary: activityLogSummary(logItem, 'Updated the tag', nameOrId(logItem?.detail?.name, logItem?.item_id)),
            description: (
                <>
                    <ActivityLogUserName logItem={logItem} /> updated the tag{' '}
                    <strong>{nameOrId(logItem?.detail?.name, logItem?.item_id)}</strong>
                </>
            ),
        }
    }

    return defaultDescriber(logItem, asNotification, nameOrId(logItem?.detail?.name, logItem?.item_id))
}

function taggedItemActivityDescriber(logItem: ActivityLogItem, asNotification?: boolean): HumanizedChange {
    const context = logItem?.detail?.context
    const tagName = context?.tag_name || ''
    const relatedObjectDesc = getRelatedObjectDescription(context) // No preposition for "tagged"
    const relatedObjectDescFrom = getRelatedObjectDescription(context, 'from')

    if (logItem.activity == 'created') {
        return {
            summary: activityLogSummary(
                logItem,
                <>
                    Added tag <strong>{tagName}</strong>
                </>,
                relatedObjectDesc
            ),
            description: (
                <>
                    <ActivityLogUserName logItem={logItem} /> tagged {relatedObjectDesc} with tag{' '}
                    <strong>{tagName}</strong>
                </>
            ),
        }
    }

    if (logItem.activity == 'deleted') {
        return {
            summary: activityLogSummary(
                logItem,
                <>
                    Removed tag <strong>{tagName}</strong>
                </>,
                relatedObjectDesc
            ),
            description: (
                <>
                    <ActivityLogUserName logItem={logItem} /> removed tag <strong>{tagName}</strong>{' '}
                    {relatedObjectDescFrom}
                </>
            ),
        }
    }

    return defaultDescriber(logItem, asNotification, tagName)
}
