import type { KeyboardEvent } from 'react'

import type {
    AlertNotificationPagerDutyInput,
    AlertNotificationUrlInput,
} from 'lib/components/AlertDestinations/alertDestinationTypes'

import type { IntegrationType } from '~/types'

import type { PlatformAlertDestinationTypeEnumApi } from '../generated/api.schemas'
import type { DESTINATION_TYPE_OPTIONS } from './platformAlertDestinations'

export type PlatformAlertDestinationField =
    | { kind: 'slack-loading' }
    | { kind: 'slack-error'; onRetry: () => void }
    | { kind: 'slack-unconnected'; onConnected: (integrationId: number) => void }
    | {
          kind: 'slack-connected'
          integration: IntegrationType
          onIntegrationChange?: (integrationId: number | null) => void
          channel: string | null
          onChannelChange: (value: string | null) => void
      }
    | { kind: 'url'; input: AlertNotificationUrlInput; value: string; onChange: (value: string) => void }
    | ({ kind: 'pagerduty' } & AlertNotificationPagerDutyInput)

export interface PlatformAlertDestinationFormViewProps {
    typeOptions: typeof DESTINATION_TYPE_OPTIONS
    selectedType: PlatformAlertDestinationTypeEnumApi | undefined
    onTypeChange: (type: PlatformAlertDestinationTypeEnumApi) => void
    field?: PlatformAlertDestinationField
    onAdd: () => void
    onAddEnter: (event: KeyboardEvent<HTMLInputElement>) => void
    addDisabledReason?: string
}

export const PAGERDUTY_INTEGRATION_KEY_HELP =
    'In PagerDuty, add an "Events API v2" integration to the service you want to page and paste its integration key here. An incident opens when the alert starts firing and resolves when it stops.'
