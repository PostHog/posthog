import { BindLogic, useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect } from 'react'

import { IconPencil } from '@posthog/icons'
import { Spinner } from '@posthog/lemon-ui'
import { Spinner as QuillSpinner } from '@posthog/quill'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { useOnMountEffect } from 'lib/hooks/useOnMountEffect'
import { useAttachedLogic } from 'lib/logic/scenes/useAttachedLogic'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { urls } from 'scenes/urls'

import { Query } from '~/queries/Query/Query'

import { CustomerJourneySelect } from 'products/customer_analytics/frontend/components/CustomerJourneys/CustomerJourneySelect'
import { CustomerJourneysEmptyState } from 'products/customer_analytics/frontend/components/CustomerJourneys/CustomerJourneysEmptyState'
import { customerJourneysLogic } from 'products/customer_analytics/frontend/components/CustomerJourneys/customerJourneysLogic'

import { NotebookNodeAttributeProperties, NotebookNodeProps, NotebookNodeType } from '../../types'
import { getCustomerProfileRemoveMenuItem } from '../customerProfileNotebookNodeMenu'
import { createPostHogWidgetNode } from '../NodeWrapper'
import { notebookNodeLogic } from '../notebookNodeLogic'
import { getLogicKey } from '../utils'

type NotebookNodeCustomerJourneyAttributes = {
    personId?: string
    groupKey?: string
    groupTypeIndex?: number
    tabId: string
}

const Component = ({ attributes }: NotebookNodeProps<NotebookNodeCustomerJourneyAttributes>): JSX.Element | null => {
    const isJourneysEnabled = useFeatureFlag('CUSTOMER_ANALYTICS_JOURNEYS')
    const quillSurface = useQuillSurface()
    const { expanded, notebookLogic } = useValues(notebookNodeLogic)
    const { setMenuItems, setTitlePlaceholder, setSettingsDisabledReason } = useActions(notebookNodeLogic)
    const { personId, groupKey, groupTypeIndex, tabId } = attributes
    const logicKey = getLogicKey({ personId, groupKey, tabId })

    const logic = customerJourneysLogic({ key: logicKey, personId, groupKey, groupTypeIndex })
    useAttachedLogic(logic, notebookLogic)
    const { journeyOptions, journeysLoading, activeInsightLoading, filteredQuery, activeJourney } = useValues(logic)

    useEffect(() => {
        if (activeJourney) {
            setTitlePlaceholder(`Customer journey - ${activeJourney.name}`)
        }
    }, [setTitlePlaceholder, activeJourney])

    // The settings panel only selects between journeys, so it has nothing to offer until one exists
    useEffect(() => {
        setSettingsDisabledReason(
            !journeysLoading && journeyOptions.length === 0 ? 'Create a journey to configure this panel' : null
        )
    }, [setSettingsDisabledReason, journeysLoading, journeyOptions.length])

    useOnMountEffect(() => {
        const removeMenuItem = getCustomerProfileRemoveMenuItem(NotebookNodeType.CustomerJourney)
        const editJourneysMenuItem = {
            label: 'Edit journeys',
            onClick: () => router.actions.push(urls.customerAnalyticsJourneys()),
            sideIcon: <IconPencil />,
        }
        if (removeMenuItem) {
            setMenuItems([editJourneysMenuItem, removeMenuItem])
            return
        }
        setMenuItems([editJourneysMenuItem])
    })

    if (journeysLoading || activeInsightLoading) {
        return (
            <div className="flex items-center justify-center p-8" data-quill={quillSurface ? '' : undefined}>
                {quillSurface ? <QuillSpinner /> : <Spinner />}
            </div>
        )
    }

    if (journeyOptions.length === 0) {
        return <CustomerJourneysEmptyState embedded />
    }

    if (!isJourneysEnabled || !expanded || !filteredQuery) {
        return null
    }

    return (
        <Query
            query={filteredQuery}
            attachTo={notebookLogic}
            readOnly
            context={{
                insightProps: {
                    dashboardItemId: `new-AdHoc.${logicKey}`,
                    query: filteredQuery,
                },
            }}
        />
    )
}

const Settings = ({
    attributes,
}: NotebookNodeAttributeProperties<NotebookNodeCustomerJourneyAttributes>): JSX.Element => {
    const { personId, groupKey, groupTypeIndex, tabId } = attributes
    const logicKey = getLogicKey({ personId, groupKey, tabId })

    return (
        <BindLogic logic={customerJourneysLogic} props={{ key: logicKey, personId, groupKey, groupTypeIndex }}>
            <div className="flex items-center gap-2 p-2">
                <CustomerJourneySelect type="secondary" />
            </div>
        </BindLogic>
    )
}

export const NotebookNodeCustomerJourney = createPostHogWidgetNode<NotebookNodeCustomerJourneyAttributes>({
    nodeType: NotebookNodeType.CustomerJourney,
    titlePlaceholder: 'Customer journey',
    Component,
    Settings,
    resizeable: false,
    expandable: true,
    startExpanded: true,
    attributes: {
        personId: {},
        groupKey: {},
        groupTypeIndex: {},
        tabId: {},
    },
})
