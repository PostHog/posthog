/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
/**
 * * `slack` - Slack
 * * `webhook` - Webhook
 * * `teams` - Microsoft Teams
 * * `discord` - Discord
 * * `pagerduty` - PagerDuty
 * * `incident_io` - incident.io
 */
export type AlertReceiverTypeEnumApi = (typeof AlertReceiverTypeEnumApi)[keyof typeof AlertReceiverTypeEnumApi]

export const AlertReceiverTypeEnumApi = {
    Slack: 'slack',
    Webhook: 'webhook',
    Teams: 'teams',
    Discord: 'discord',
    Pagerduty: 'pagerduty',
    IncidentIo: 'incident_io',
} as const

/**
 * * `critical` - critical
 * * `error` - error
 * * `warning` - warning
 * * `info` - info
 */
export type PagerDutySeverityEnumApi = (typeof PagerDutySeverityEnumApi)[keyof typeof PagerDutySeverityEnumApi]

export const PagerDutySeverityEnumApi = {
    Critical: 'critical',
    Error: 'error',
    Warning: 'warning',
    Info: 'info',
} as const

/**
 * * `us` - us
 * * `eu` - eu
 */
export type PagerDutyRegionEnumApi = (typeof PagerDutyRegionEnumApi)[keyof typeof PagerDutyRegionEnumApi]

export const PagerDutyRegionEnumApi = {
    Us: 'us',
    Eu: 'eu',
} as const

export interface AlertReceiverApi {
    /** ID of the receiver. Routes name it in receiver_id. */
    id: string
    /** Name of the receiver, unique in the project. */
    name: string
    /** Notification destination type.
     *
     * * `slack` - Slack
     * * `webhook` - Webhook
     * * `teams` - Microsoft Teams
     * * `discord` - Discord
     * * `pagerduty` - PagerDuty
     * * `incident_io` - incident.io */
    type: AlertReceiverTypeEnumApi
    /** Whether routes send to this receiver. A disabled receiver gets nothing. */
    enabled: boolean
    /** How many routes send to this receiver. Deleting the receiver deletes them. */
    route_count: number
    /** Integration ID of the Slack workspace. Set when type=slack. */
    slack_workspace_id?: number
    /** Slack channel ID. Set when type=slack. */
    slack_channel_id?: string
    /** Human-readable Slack channel name. Set when type=slack. */
    slack_channel_name?: string
    /** Webhook endpoint reduced to scheme and host. The path, query and userinfo carry the secret. */
    webhook_url?: string
    /** PagerDuty integration key reduced to its last four characters. */
    pagerduty_routing_key?: string
    /** Severity of the PagerDuty incident. Unset means critical.
     *
     * * `critical` - critical
     * * `error` - error
     * * `warning` - warning
     * * `info` - info */
    pagerduty_severity?: PagerDutySeverityEnumApi
    /** PagerDuty service region the events go to. Unset means us.
     *
     * * `us` - us
     * * `eu` - eu */
    pagerduty_region?: PagerDutyRegionEnumApi
    /** ID of the incident.io HTTP alert source the events go to. */
    incident_io_alert_source_config_id?: string
    /** incident.io alert source secret reduced to its last four characters. */
    incident_io_secret?: string
}

export interface AlertReceiverWriteApi {
    /**
     * Name of the receiver, unique in the project.
     * @maxLength 255
     */
    name: string
    /** Whether routes send to this receiver. Defaults to true. */
    enabled?: boolean
    /** Notification destination type.
     *
     * * `slack` - Slack
     * * `webhook` - Webhook
     * * `teams` - Microsoft Teams
     * * `discord` - Discord
     * * `pagerduty` - PagerDuty
     * * `incident_io` - incident.io */
    type: AlertReceiverTypeEnumApi
    /** Integration ID for the Slack workspace. Required when type=slack. */
    slack_workspace_id?: number
    /** Slack channel ID. Required when type=slack. */
    slack_channel_id?: string
    /** Human-readable channel name for display. */
    slack_channel_name?: string
    /** HTTPS endpoint to post to. Required for webhook, teams and discord. Send it again on every update that changes the destination, because reads return it redacted. */
    webhook_url?: string
    /** Integration key of a PagerDuty Events API v2 integration. Required when type=pagerduty. Send it again on every update that changes the destination, because reads return it redacted. */
    pagerduty_routing_key?: string
    /** Severity PagerDuty records on the incident. Used when type=pagerduty. Defaults to critical.
     *
     * * `critical` - critical
     * * `error` - error
     * * `warning` - warning
     * * `info` - info */
    pagerduty_severity?: PagerDutySeverityEnumApi
    /** PagerDuty service region of the account. Used when type=pagerduty. Defaults to us.
     *
     * * `us` - us
     * * `eu` - eu */
    pagerduty_region?: PagerDutyRegionEnumApi
    /**
     * ID of an incident.io HTTP alert source, the last part of its URL. Required when type=incident_io.
     * @pattern ^[0-9A-Za-z]{26}$
     */
    incident_io_alert_source_config_id?: string
    /** Secret of the incident.io HTTP alert source, sent as a bearer token. Required when type=incident_io. Send it again on every update that changes the destination, because reads return it redacted. */
    incident_io_secret?: string
}

export interface PatchedAlertReceiverWriteApi {
    /**
     * Name of the receiver, unique in the project.
     * @maxLength 255
     */
    name?: string
    /** Whether routes send to this receiver. Defaults to true. */
    enabled?: boolean
    /** Notification destination type.
     *
     * * `slack` - Slack
     * * `webhook` - Webhook
     * * `teams` - Microsoft Teams
     * * `discord` - Discord
     * * `pagerduty` - PagerDuty
     * * `incident_io` - incident.io */
    type?: AlertReceiverTypeEnumApi
    /** Integration ID for the Slack workspace. Required when type=slack. */
    slack_workspace_id?: number
    /** Slack channel ID. Required when type=slack. */
    slack_channel_id?: string
    /** Human-readable channel name for display. */
    slack_channel_name?: string
    /** HTTPS endpoint to post to. Required for webhook, teams and discord. Send it again on every update that changes the destination, because reads return it redacted. */
    webhook_url?: string
    /** Integration key of a PagerDuty Events API v2 integration. Required when type=pagerduty. Send it again on every update that changes the destination, because reads return it redacted. */
    pagerduty_routing_key?: string
    /** Severity PagerDuty records on the incident. Used when type=pagerduty. Defaults to critical.
     *
     * * `critical` - critical
     * * `error` - error
     * * `warning` - warning
     * * `info` - info */
    pagerduty_severity?: PagerDutySeverityEnumApi
    /** PagerDuty service region of the account. Used when type=pagerduty. Defaults to us.
     *
     * * `us` - us
     * * `eu` - eu */
    pagerduty_region?: PagerDutyRegionEnumApi
    /**
     * ID of an incident.io HTTP alert source, the last part of its URL. Required when type=incident_io.
     * @pattern ^[0-9A-Za-z]{26}$
     */
    incident_io_alert_source_config_id?: string
    /** Secret of the incident.io HTTP alert source, sent as a bearer token. Required when type=incident_io. Send it again on every update that changes the destination, because reads return it redacted. */
    incident_io_secret?: string
}

export interface AlertRouteMatcherApi {
    /** Name of an alert label, such as team. */
    label: string
    /** The value the label must equal, such as checkout. */
    value: string
}

/**
 * * `firing` - firing
 * * `resolved` - resolved
 * * `errored` - errored
 * * `broken` - broken
 */
export type PlatformAlertDestinationEventKindEnumApi =
    (typeof PlatformAlertDestinationEventKindEnumApi)[keyof typeof PlatformAlertDestinationEventKindEnumApi]

export const PlatformAlertDestinationEventKindEnumApi = {
    Firing: 'firing',
    Resolved: 'resolved',
    Errored: 'errored',
    Broken: 'broken',
} as const

export interface AlertRouteApi {
    /** ID of the route. */
    id: string
    /** ID of the receiver this route sends to. */
    receiver_id: string
    /** Label conditions, all of which must hold for an alert to match. An empty list matches every alert in the project. */
    matchers: AlertRouteMatcherApi[]
    /** The alert transitions the receiver hears about through this route. An incident receiver, PagerDuty or incident.io, hears the trigger and resolve of every firing, whatever this lists. */
    event_kinds: PlatformAlertDestinationEventKindEnumApi[]
    /** Whether this route sends. */
    enabled: boolean
}

export interface AlertRouteWriteApi {
    /** ID of the receiver this route sends to. */
    receiver_id: string
    /** Label conditions, all of which must hold for an alert to match. An empty list matches every alert in the project. */
    matchers?: AlertRouteMatcherApi[]
    /**
     * The alert transitions the receiver hears about through this route. An incident receiver, PagerDuty or incident.io, hears the trigger and resolve of every firing, whatever this lists. Defaults to every kind.
     * @minItems 1
     */
    event_kinds?: PlatformAlertDestinationEventKindEnumApi[]
    /** Whether this route sends. Defaults to true. */
    enabled?: boolean
}

export interface PatchedAlertRouteWriteApi {
    /** ID of the receiver this route sends to. */
    receiver_id?: string
    /** Label conditions, all of which must hold for an alert to match. An empty list matches every alert in the project. */
    matchers?: AlertRouteMatcherApi[]
    /**
     * The alert transitions the receiver hears about through this route. An incident receiver, PagerDuty or incident.io, hears the trigger and resolve of every firing, whatever this lists. Defaults to every kind.
     * @minItems 1
     */
    event_kinds?: PlatformAlertDestinationEventKindEnumApi[]
    /** Whether this route sends. Defaults to true. */
    enabled?: boolean
}

/**
 * The alert's labels, by name, such as {"team": "checkout"}. Unsaved labels work too.
 */
export type AlertRouteMatchingRequestApiLabels = { [key: string]: string }

export interface AlertRouteMatchingRequestApi {
    /** The alert's labels, by name, such as {"team": "checkout"}. Unsaved labels work too. */
    labels: AlertRouteMatchingRequestApiLabels
}

export interface AlertRouteMatchApi {
    /** A route these labels match. */
    route: AlertRouteApi
    /** The receiver the route sends to. */
    receiver: AlertReceiverApi
}

/**
 * * `logs` - Logs
 * * `insight` - Insight
 * * `warehouse_source` - Warehouse source
 * * `warehouse_destination` - Warehouse destination
 * * `metrics` - Metrics
 * * `traces` - Traces
 * * `error_tracking` - Error tracking
 */
export type PlatformAlertConfigurationSourceKindEnumApi =
    (typeof PlatformAlertConfigurationSourceKindEnumApi)[keyof typeof PlatformAlertConfigurationSourceKindEnumApi]

export const PlatformAlertConfigurationSourceKindEnumApi = {
    Logs: 'logs',
    Insight: 'insight',
    WarehouseSource: 'warehouse_source',
    WarehouseDestination: 'warehouse_destination',
    Metrics: 'metrics',
    Traces: 'traces',
    ErrorTracking: 'error_tracking',
} as const

/**
 * * `threshold` - Threshold
 * * `appearance` - Appearance
 */
export type PlatformAlertKindEnumApi = (typeof PlatformAlertKindEnumApi)[keyof typeof PlatformAlertKindEnumApi]

export const PlatformAlertKindEnumApi = {
    Threshold: 'threshold',
    Appearance: 'appearance',
} as const

/**
 * * `day` - Day
 * * `week` - Week
 * * `month` - Month
 */
export type CalendarUnitEnumApi = (typeof CalendarUnitEnumApi)[keyof typeof CalendarUnitEnumApi]

export const CalendarUnitEnumApi = {
    Day: 'day',
    Week: 'week',
    Month: 'month',
} as const

export interface AlertScheduleRestrictionWindowApi {
    /** Start time HH:MM (24-hour, project timezone). Inclusive. Each window must span ≥ 30 minutes on the local daily timeline (half-open [start, end)). */
    start: string
    /** End time HH:MM (24-hour). Exclusive (half-open interval). Each window must span ≥ 30 minutes locally. */
    end: string
}

export interface AlertScheduleRestrictionApi {
    /** Blocked local time windows when the alert must not run. Overlapping or identical windows are merged when saved. At most five windows before normalization; empty array clears quiet hours. */
    blocked_windows: AlertScheduleRestrictionWindowApi[]
}

/**
 * * `single` - Single
 * * `by_result_labels` - By result labels
 */
export type GroupingModeEnumApi = (typeof GroupingModeEnumApi)[keyof typeof GroupingModeEnumApi]

export const GroupingModeEnumApi = {
    Single: 'single',
    ByResultLabels: 'by_result_labels',
} as const

/**
 * * `degrade_visible` - Degrade visible
 */
export type OnOverflowEnumApi = (typeof OnOverflowEnumApi)[keyof typeof OnOverflowEnumApi]

export const OnOverflowEnumApi = {
    DegradeVisible: 'degrade_visible',
} as const

export interface GroupingApi {
    /** single keeps one instance for the whole alert. by_result_labels keeps one instance per distinct value of the labels in keys, so each group fires and resolves on its own.
     *
     * * `single` - Single
     * * `by_result_labels` - By result labels */
    mode: GroupingModeEnumApi
    /** Result labels whose values make a group, such as service_name. Empty for mode single, required for by_result_labels. Changing them deletes the existing instances and closes their notification threads without a message. */
    keys?: string[]
    /**
     * Most instances the alert keeps at once. Groups past it are not tracked, and the last message says how many were left out.
     * @minimum 1
     * @maximum 100
     */
    max_instances?: number
    /** What happens to groups past max_instances. degrade_visible names how many were left out.
     *
     * * `degrade_visible` - Degrade visible */
    on_overflow?: OnOverflowEnumApi
}

/**
 * * `resolve` - Resolve
 * * `keep_last_state` - Keep last state
 * * `breaching` - Breaching
 * * `no_data` - No data
 * * `notify_no_data` - No data, and notify
 */
export type OnMissingDataEnumApi = (typeof OnMissingDataEnumApi)[keyof typeof OnMissingDataEnumApi]

export const OnMissingDataEnumApi = {
    Resolve: 'resolve',
    KeepLastState: 'keep_last_state',
    Breaching: 'breaching',
    NoData: 'no_data',
    NotifyNoData: 'notify_no_data',
} as const

/**
 * * `ok` - OK
 * * `errored` - Errored
 * * `broken` - Broken
 */
export type PlatformAlertCheckStatusEnumApi =
    (typeof PlatformAlertCheckStatusEnumApi)[keyof typeof PlatformAlertCheckStatusEnumApi]

export const PlatformAlertCheckStatusEnumApi = {
    Ok: 'ok',
    Errored: 'errored',
    Broken: 'broken',
} as const

/**
 * * `source` - Source
 * * `platform` - Platform
 */
export type PlatformAlertOwnerEnumApi = (typeof PlatformAlertOwnerEnumApi)[keyof typeof PlatformAlertOwnerEnumApi]

export const PlatformAlertOwnerEnumApi = {
    Source: 'source',
    Platform: 'platform',
} as const

/**
 * * `not_firing` - Not firing
 * * `firing` - Firing
 * * `no_data` - No data
 * * `errored` - Errored
 * * `snoozed` - Snoozed
 * * `broken` - Broken
 */
export type PlatformAlertStateEnumApi = (typeof PlatformAlertStateEnumApi)[keyof typeof PlatformAlertStateEnumApi]

export const PlatformAlertStateEnumApi = {
    NotFiring: 'not_firing',
    Firing: 'firing',
    NoData: 'no_data',
    Errored: 'errored',
    Snoozed: 'snoozed',
    Broken: 'broken',
} as const

/**
 * Result labels and their values for the group this instance tracks, such as {"service_name": "checkout"}. Empty when the source does not group results.
 */
export type PlatformAlertApiLabels = { [key: string]: string }

export interface PlatformAlertApi {
    /** Unique identifier of this alert instance. */
    readonly id: string
    /** Key of the result group this instance tracks. Empty when the source does not group results. */
    readonly grouping_key: string
    /** Current state of this alert instance.
     *
     * * `not_firing` - Not firing
     * * `firing` - Firing
     * * `no_data` - No data
     * * `errored` - Errored
     * * `snoozed` - Snoozed
     * * `broken` - Broken */
    readonly state: PlatformAlertStateEnumApi
    /**
     * When the current firing started. Null when the instance is not firing.
     * @nullable
     */
    readonly firing_started_at: string | null
    /**
     * When a notification was last sent for this instance.
     * @nullable
     */
    readonly last_notified_at: string | null
    /**
     * Time until which notifications are snoozed. Null when not snoozed.
     * @nullable
     */
    readonly snooze_until: string | null
    /** Result labels and their values for the group this instance tracks, such as {"service_name": "checkout"}. Empty when the source does not group results. */
    readonly labels: PlatformAlertApiLabels
}

/**
 * * `human` - Human
 * * `service_account` - Service account
 */
export type UserTypeEnumApi = (typeof UserTypeEnumApi)[keyof typeof UserTypeEnumApi]

export const UserTypeEnumApi = {
    Human: 'human',
    ServiceAccount: 'service_account',
} as const

/**
 * * `engineering` - Engineering
 * * `data` - Data
 * * `product` - Product Management
 * * `founder` - Founder
 * * `leadership` - Leadership
 * * `marketing` - Marketing
 * * `sales` - Sales / Success
 * * `student` - Student
 * * `other` - Other
 */
export type RoleAtOrganizationEnumApi = (typeof RoleAtOrganizationEnumApi)[keyof typeof RoleAtOrganizationEnumApi]

export const RoleAtOrganizationEnumApi = {
    Engineering: 'engineering',
    Data: 'data',
    Product: 'product',
    Founder: 'founder',
    Leadership: 'leadership',
    Marketing: 'marketing',
    Sales: 'sales',
    Student: 'student',
    Other: 'other',
} as const

export type BlankEnumApi = (typeof BlankEnumApi)[keyof typeof BlankEnumApi]

export const BlankEnumApi = {
    '': '',
} as const

/**
 * @nullable
 */
export type UserBasicApiHedgehogConfig = { [key: string]: unknown } | null

export interface UserBasicApi {
    readonly id: number
    readonly uuid: string
    /**
     * @maxLength 200
     * @nullable
     */
    distinct_id?: string | null
    /** Whether this user is a human or a service account.
     *
     * * `human` - Human
     * * `service_account` - Service account */
    readonly type: UserTypeEnumApi
    /** @maxLength 150 */
    first_name?: string
    /** @maxLength 150 */
    last_name?: string
    /** @maxLength 254 */
    email: string
    /** @nullable */
    is_email_verified?: boolean | null
    /** @nullable */
    readonly hedgehog_config: UserBasicApiHedgehogConfig
    role_at_organization?: RoleAtOrganizationEnumApi | BlankEnumApi | null
}

export interface PlatformAlertStateIntervalApi {
    /** Interval start, inclusive. */
    start: string
    /** Interval end, exclusive. */
    end: string
    /** The whole alert's state during the interval.
     *
     * * `not_firing` - Not firing
     * * `firing` - Firing
     * * `no_data` - No data
     * * `errored` - Errored
     * * `snoozed` - Snoozed
     * * `broken` - Broken */
    state: PlatformAlertStateEnumApi
    /** Whether the alert was enabled during the interval. */
    enabled: boolean
}

/**
 * * `slack` - Slack
 * * `discord` - Discord
 * * `webhook` - Webhook
 * * `teams` - Microsoft Teams
 * * `pagerduty` - PagerDuty
 * * `incident_io` - incident.io
 * * `email` - Email
 * * `in_app` - In-app notification
 */
export type DestinationTypeEnumApi = (typeof DestinationTypeEnumApi)[keyof typeof DestinationTypeEnumApi]

export const DestinationTypeEnumApi = {
    Slack: 'slack',
    Discord: 'discord',
    Webhook: 'webhook',
    Teams: 'teams',
    Pagerduty: 'pagerduty',
    IncidentIo: 'incident_io',
    Email: 'email',
    InApp: 'in_app',
} as const

/**
 * Source-specific settings. The shape depends on source_kind. The bound the alert is evaluated against is under the condition key.
 */
export type PlatformAlertConfigurationApiSourceConfig = { [key: string]: unknown }

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type PlatformAlertConfigurationApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type PlatformAlertConfigurationApiAnnotations = { [key: string]: string }

/**
 * When each infrastructure-as-code client last read or changed this alert, keyed by client name, such as `terraform`. A Terraform run reads every alert it manages, so a recent time means Terraform still manages the alert. Empty when no such client has read or changed it. A Terraform provider older than 1.1.6 also stamps an alert when a plan imports it, even if nobody applies that import.
 */
export type PlatformAlertConfigurationApiManagedVia = { [key: string]: string }

export interface PlatformAlertConfigurationApi {
    /** Unique identifier of the alert configuration. */
    readonly id: string
    /** Human-readable name of the alert. */
    readonly name: string
    /** Whether the alert is evaluated on schedule. */
    readonly enabled: boolean
    /** Product whose data the alert evaluates.
     *
     * * `logs` - Logs
     * * `insight` - Insight
     * * `warehouse_source` - Warehouse source
     * * `warehouse_destination` - Warehouse destination
     * * `metrics` - Metrics
     * * `traces` - Traces
     * * `error_tracking` - Error tracking */
    readonly source_kind: PlatformAlertConfigurationSourceKindEnumApi
    /** How the alert's checks decide. threshold compares a value with a bound. appearance announces each new, or returning, identity once, such as a new log pattern.
     *
     * * `threshold` - Threshold
     * * `appearance` - Appearance */
    readonly alert_kind: PlatformAlertKindEnumApi
    /** Source-specific settings. The shape depends on source_kind. The bound the alert is evaluated against is under the condition key. */
    readonly source_config: PlatformAlertConfigurationApiSourceConfig
    /** Minutes between scheduled checks. Applies when recurrence_unit is null. */
    readonly check_interval_minutes: number
    /** Calendar unit the alert recurs on. Null means it recurs on check_interval_minutes.
     *
     * * `day` - Day
     * * `week` - Week
     * * `month` - Month */
    readonly recurrence_unit: CalendarUnitEnumApi | null
    /**
     * Local time (HH:MM in the project timezone) a calendar recurrence lands on. Null means the default anchor for the unit.
     * @nullable
     */
    readonly anchor_time: string | null
    /** Number of recent checks considered when deciding to fire. */
    readonly evaluation_periods: number
    /** Number of breaching checks within evaluation_periods required to fire. */
    readonly datapoints_to_alarm: number
    /** Minimum minutes between notifications for the same alert. */
    readonly cooldown_minutes: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. */
    readonly send_resolved: boolean
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not run. Null means no quiet hours. */
    readonly schedule_restriction: AlertScheduleRestrictionApi | null
    /**
     * When the next check is due. Null when no check is scheduled.
     * @nullable
     */
    readonly next_check_at: string | null
    /** Number of checks in a row that failed to evaluate. */
    readonly consecutive_failures: number
    /**
     * ID of the legacy source configuration this row was backfilled from. Null for alerts created on the platform.
     * @nullable
     */
    readonly legacy_configuration_id: string | null
    /** How the alert splits its results into instances. */
    readonly grouping: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    readonly on_missing_data: OnMissingDataEnumApi
    /**
     * Time until which every instance's notifications are muted. Null when not muted. An instance's own snooze_until mutes one group, and the later of the two holds.
     * @nullable
     */
    readonly snooze_until: string | null
    /** Whether the alert's checks succeed. Holds for every instance, because a failed check names no group.
     *
     * * `ok` - OK
     * * `errored` - Errored
     * * `broken` - Broken */
    readonly check_status: PlatformAlertCheckStatusEnumApi
    /** New groups the last successful check could not track because the alert already held grouping.max_instances instances. 0 when every group fit. */
    readonly overflowed_groups: number
    /** Whether the last successful check cut its results before counting overflowed_groups. When true, more groups than overflowed_groups may be untracked. */
    readonly overflow_is_lower_bound: boolean
    /** Which stack evaluates and delivers the alert. Only an alert the platform owns can be edited here. The source product's own API edits the rest.
     *
     * * `source` - Source
     * * `platform` - Platform */
    readonly owner: PlatformAlertOwnerEnumApi
    /** When the configuration was created. */
    readonly created_at: string
    /** When the configuration was last changed. */
    readonly updated_at: string
    /** Runtime state for each result group of this configuration. */
    readonly alerts: readonly PlatformAlertApi[]
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    readonly labels: PlatformAlertConfigurationApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    readonly annotations: PlatformAlertConfigurationApiAnnotations
    /** When each infrastructure-as-code client last read or changed this alert, keyed by client name, such as `terraform`. A Terraform run reads every alert it manages, so a recent time means Terraform still manages the alert. Empty when no such client has read or changed it. A Terraform provider older than 1.1.6 also stamps an alert when a plan imports it, even if nobody applies that import. */
    readonly managed_via: PlatformAlertConfigurationApiManagedVia
    /** Who created the alert. Null when it was created by a system or the user is gone. Set on reads of the list and of one alert. */
    readonly created_by: UserBasicApi | null
    /**
     * When the alert was last checked. Null when it has not been checked, or when its check history could not be read.
     * @nullable
     */
    readonly last_checked_at: string | null
    /**
     * Error from the alert's last check in the past day, or null when that check succeeded.
     * @nullable
     */
    readonly last_error_message: string | null
    /** The whole alert's state over the past 24 hours, oldest first. Each interval holds one state and one enabled setting. Empty on a create or an edit. */
    readonly state_timeline: readonly PlatformAlertStateIntervalApi[]
    /** Types of the alert's enabled notification destinations, such as slack. Empty when it has none. */
    readonly destination_types: readonly DestinationTypeEnumApi[]
}

export interface PaginatedPlatformAlertConfigurationListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: PlatformAlertConfigurationApi[]
}

/**
 * Product whose data the alert evaluates. It cannot change after the create.
 */
export type ErrorTrackingPlatformAlertConfigurationCreateApiSourceKind =
    (typeof ErrorTrackingPlatformAlertConfigurationCreateApiSourceKind)[keyof typeof ErrorTrackingPlatformAlertConfigurationCreateApiSourceKind]

export const ErrorTrackingPlatformAlertConfigurationCreateApiSourceKind = {
    ErrorTracking: 'error_tracking',
} as const

export type ErrorTrackingPlatformAlertFiltersApiPropertiesItem = { [key: string]: unknown }

/**
 * Which issues and exceptions the alert announces, in the shape error tracking's destinations use.
 */
export interface ErrorTrackingPlatformAlertFiltersApi {
    /**
     * Property filters on the exception event. Every filter must match. At most 20 filters.
     * @maxItems 20
     */
    properties?: ErrorTrackingPlatformAlertFiltersApiPropertiesItem[]
}

export type ErrorTrackingPlatformAlertTriggerApi =
    (typeof ErrorTrackingPlatformAlertTriggerApi)[keyof typeof ErrorTrackingPlatformAlertTriggerApi]

export const ErrorTrackingPlatformAlertTriggerApi = {
    IssueCreated: 'issue_created',
    IssueReopened: 'issue_reopened',
    IssueAssigned: 'issue_assigned',
} as const

export interface ErrorTrackingPlatformAlertConditionApi {
    /**
     * The issue changes the alert announces. Each matching change is announced once.
     * @minItems 1
     */
    triggers: ErrorTrackingPlatformAlertTriggerApi[]
}

export interface ErrorTrackingPlatformAlertConfigApi {
    /** The issues and exceptions the alert announces. */
    filters?: ErrorTrackingPlatformAlertFiltersApi
    /** The issue changes the alert announces. */
    condition: ErrorTrackingPlatformAlertConditionApi
}

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type ErrorTrackingPlatformAlertConfigurationCreateApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type ErrorTrackingPlatformAlertConfigurationCreateApiAnnotations = { [key: string]: string }

/**
 * The settings of a new alert. Every one but source_config has a default, which is stored.
 */
export interface ErrorTrackingPlatformAlertConfigurationCreateApi {
    /** Product whose data the alert evaluates. It cannot change after the create. */
    source_kind: ErrorTrackingPlatformAlertConfigurationCreateApiSourceKind
    /**
     * Human-readable name of the alert. Defaults to 'Untitled alert'.
     * @maxLength 255
     */
    name?: string
    /** Whether the alert is evaluated on schedule. Defaults to true. */
    enabled?: boolean
    /** Settings for a error_tracking alert. The bound the alert is evaluated against is under condition. */
    source_config: ErrorTrackingPlatformAlertConfigApi
    /** How the alert splits its results into instances. Defaults to mode single. */
    grouping?: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve. Defaults to resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. Defaults to null. */
    schedule_restriction?: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441. Defaults to 1.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods?: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods. Defaults to 1.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm?: number
    /**
     * Minimum minutes between notifications for the same alert. Defaults to 0.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes?: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. Defaults to true. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: ErrorTrackingPlatformAlertConfigurationCreateApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: ErrorTrackingPlatformAlertConfigurationCreateApiAnnotations
}

/**
 * Product whose data the alert evaluates. It cannot change after the create.
 */
export type LogsPlatformAlertConfigurationCreateApiSourceKind =
    (typeof LogsPlatformAlertConfigurationCreateApiSourceKind)[keyof typeof LogsPlatformAlertConfigurationCreateApiSourceKind]

export const LogsPlatformAlertConfigurationCreateApiSourceKind = {
    Logs: 'logs',
} as const

export type FilterLogicalOperatorApi = (typeof FilterLogicalOperatorApi)[keyof typeof FilterLogicalOperatorApi]

export const FilterLogicalOperatorApi = {
    And: 'AND',
    Or: 'OR',
} as const

export type PropertyOperatorApi = (typeof PropertyOperatorApi)[keyof typeof PropertyOperatorApi]

export const PropertyOperatorApi = {
    Exact: 'exact',
    IsNot: 'is_not',
    Icontains: 'icontains',
    NotIcontains: 'not_icontains',
    StartsWith: 'starts_with',
    NotStartsWith: 'not_starts_with',
    EndsWith: 'ends_with',
    NotEndsWith: 'not_ends_with',
    Regex: 'regex',
    NotRegex: 'not_regex',
    Gt: 'gt',
    Gte: 'gte',
    Lt: 'lt',
    Lte: 'lte',
    IsSet: 'is_set',
    IsNotSet: 'is_not_set',
    IsDateExact: 'is_date_exact',
    IsDateBefore: 'is_date_before',
    IsDateAfter: 'is_date_after',
    Between: 'between',
    NotBetween: 'not_between',
    Min: 'min',
    Max: 'max',
    In: 'in',
    NotIn: 'not_in',
    IsCleanedPathExact: 'is_cleaned_path_exact',
    IsCleanedPathNotExact: 'is_cleaned_path_not_exact',
    FlagEvaluatesTo: 'flag_evaluates_to',
    SemverEq: 'semver_eq',
    SemverNeq: 'semver_neq',
    SemverGt: 'semver_gt',
    SemverGte: 'semver_gte',
    SemverLt: 'semver_lt',
    SemverLte: 'semver_lte',
    SemverTilde: 'semver_tilde',
    SemverCaret: 'semver_caret',
    SemverWildcard: 'semver_wildcard',
    IcontainsMulti: 'icontains_multi',
    NotIcontainsMulti: 'not_icontains_multi',
} as const

export interface EventPropertyFilterApi {
    key: string
    label?: string | null
    operator?: PropertyOperatorApi | null
    /** Event properties */
    type?: 'event'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface PersonPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    /** Person properties */
    type?: 'person'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface PersonMetadataPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    /** Top-level columns on the persons table (e.g. created_at), not properties JSON */
    type?: 'person_metadata'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export type Key10Api = (typeof Key10Api)[keyof typeof Key10Api]

export const Key10Api = {
    TagName: 'tag_name',
    Text: 'text',
    Href: 'href',
    Selector: 'selector',
} as const

export interface ElementPropertyFilterApi {
    key: Key10Api
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'element'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface EventMetadataPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'event_metadata'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface SessionPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'session'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface CohortPropertyFilterApi {
    /** Set by the feature flag API when the cohort is deleted or does not exist. */
    cohort_deleted?: boolean | null
    /** Set by the feature flag API when the cohort does not exist, so it cannot be restored. */
    cohort_missing?: boolean | null
    cohort_name?: string | null
    key?: 'id'
    label?: string | null
    operator?: PropertyOperatorApi | null
    type?: 'cohort'
    value: number
}

export type DurationTypeApi = (typeof DurationTypeApi)[keyof typeof DurationTypeApi]

export const DurationTypeApi = {
    Duration: 'duration',
    ActiveSeconds: 'active_seconds',
    InactiveSeconds: 'inactive_seconds',
} as const

export interface RecordingPropertyFilterApi {
    key: DurationTypeApi | string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'recording'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface LogEntryPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'log_entry'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export type GroupPropertyFilterApiGroupKeyNames = { [key: string]: string } | null

export interface GroupPropertyFilterApi {
    group_key_names?: GroupPropertyFilterApiGroupKeyNames
    group_type_index?: number | null
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'group'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface FeaturePropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    /** Event property with "$feature/" prepended */
    type?: 'feature'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface FlagPropertyFilterApi {
    /** The key should be the flag ID */
    key: string
    label?: string | null
    /** Only flag_evaluates_to operator is allowed for flag dependencies */
    operator?: 'flag_evaluates_to'
    /** Feature flag dependency */
    type?: 'flag'
    /** The value can be true, false, or a variant name */
    value: boolean | string
}

export interface HogQLPropertyFilterApi {
    key: string
    label?: string | null
    type?: 'hogql'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export const EmptyPropertyFilterApiValue = {
    type: 'empty',
} as const
export type EmptyPropertyFilterApi = typeof EmptyPropertyFilterApiValue

export interface DataWarehousePropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'data_warehouse'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface DataWarehousePersonPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'data_warehouse_person_property'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface ErrorTrackingIssueFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'error_tracking_issue'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export type LogPropertyFilterTypeApi = (typeof LogPropertyFilterTypeApi)[keyof typeof LogPropertyFilterTypeApi]

export const LogPropertyFilterTypeApi = {
    Log: 'log',
    LogAttribute: 'log_attribute',
    LogResourceAttribute: 'log_resource_attribute',
} as const

export interface LogPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type: LogPropertyFilterTypeApi
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface MetricPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'metric_attribute'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export type SpanPropertyFilterTypeApi = (typeof SpanPropertyFilterTypeApi)[keyof typeof SpanPropertyFilterTypeApi]

export const SpanPropertyFilterTypeApi = {
    Span: 'span',
    SpanAttribute: 'span_attribute',
    SpanResourceAttribute: 'span_resource_attribute',
} as const

export interface SpanPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type: SpanPropertyFilterTypeApi
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface RevenueAnalyticsPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'revenue_analytics'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface AccountCustomPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    /** Customer analytics account custom property — the key is the property definition id */
    type?: 'account_custom_property'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface WorkflowVariablePropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'workflow_variable'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export type BehavioralEventSourceApi = (typeof BehavioralEventSourceApi)[keyof typeof BehavioralEventSourceApi]

export const BehavioralEventSourceApi = {
    Events: 'events',
    Actions: 'actions',
} as const

export type TimeUnitTypeApi = (typeof TimeUnitTypeApi)[keyof typeof TimeUnitTypeApi]

export const TimeUnitTypeApi = {
    Day: 'day',
    Week: 'week',
    Month: 'month',
    Year: 'year',
} as const

export type InlineBehavioralTypeApi = (typeof InlineBehavioralTypeApi)[keyof typeof InlineBehavioralTypeApi]

export const InlineBehavioralTypeApi = {
    PerformedEvent: 'performed_event',
    PerformedEventMultiple: 'performed_event_multiple',
} as const

export interface BehavioralPropertyFilterApi {
    /** Extra property filters the matching events must satisfy. Deliberately excludes nested behavioral/cohort filters and groups */
    event_filters?:
        | (
              | EventPropertyFilterApi
              | PersonPropertyFilterApi
              | ElementPropertyFilterApi
              | FeaturePropertyFilterApi
              | HogQLPropertyFilterApi
          )[]
        | null
    event_type: BehavioralEventSourceApi
    /** Absolute or relative (e.g. -30d) lower date bound — alternative to time_value/time_interval */
    explicit_datetime?: string | null
    explicit_datetime_to?: string | null
    /** Event name, or action id when event_type is 'actions' */
    key: string
    label?: string | null
    /** Match persons who did NOT satisfy the criterion. Not the same as a low count — zero-occurrence persons never match count operators */
    negation?: boolean | null
    /** Count comparison for performed_event_multiple, defaults to exact */
    operator?: PropertyOperatorApi | null
    /** Count threshold for performed_event_multiple */
    operator_value?: number | null
    time_interval?: TimeUnitTypeApi | null
    /** Relative time window size, paired with time_interval */
    time_value?: number | null
    /** Person performed (or didn't perform) an event in a time window. ClickHouse-only — not evaluable by flags or CDP */
    type?: 'behavioral'
    value: InlineBehavioralTypeApi
}

export interface PropertyGroupFilterValueApi {
    type: FilterLogicalOperatorApi
    values: (
        | PropertyGroupFilterValueApi
        | EventPropertyFilterApi
        | PersonPropertyFilterApi
        | PersonMetadataPropertyFilterApi
        | ElementPropertyFilterApi
        | EventMetadataPropertyFilterApi
        | SessionPropertyFilterApi
        | CohortPropertyFilterApi
        | RecordingPropertyFilterApi
        | LogEntryPropertyFilterApi
        | GroupPropertyFilterApi
        | FeaturePropertyFilterApi
        | FlagPropertyFilterApi
        | HogQLPropertyFilterApi
        | EmptyPropertyFilterApi
        | DataWarehousePropertyFilterApi
        | DataWarehousePersonPropertyFilterApi
        | ErrorTrackingIssueFilterApi
        | LogPropertyFilterApi
        | MetricPropertyFilterApi
        | SpanPropertyFilterApi
        | RevenueAnalyticsPropertyFilterApi
        | AccountCustomPropertyFilterApi
        | WorkflowVariablePropertyFilterApi
        | BehavioralPropertyFilterApi
    )[]
}

export interface PropertyGroupFilterApi {
    type: FilterLogicalOperatorApi
    values: PropertyGroupFilterValueApi[]
}

export type LogSeverityLevelApi = (typeof LogSeverityLevelApi)[keyof typeof LogSeverityLevelApi]

export const LogSeverityLevelApi = {
    Trace: 'trace',
    Debug: 'debug',
    Info: 'info',
    Warn: 'warn',
    Error: 'error',
    Fatal: 'fatal',
} as const

export interface LogsAlertFiltersApi {
    filterGroup?: PropertyGroupFilterApi | null
    serviceNames?: string[] | null
    severityLevels?: LogSeverityLevelApi[] | null
}

export type ThresholdOperatorApi = (typeof ThresholdOperatorApi)[keyof typeof ThresholdOperatorApi]

export const ThresholdOperatorApi = {
    Above: 'above',
    Below: 'below',
} as const

export type WindowMinutesEnumApi = (typeof WindowMinutesEnumApi)[keyof typeof WindowMinutesEnumApi]

export const WindowMinutesEnumApi = {
    Number5: 5,
    Number10: 10,
    Number15: 15,
    Number30: 30,
    Number60: 60,
} as const

export interface LogsPlatformAlertConditionApi {
    /**
     * Number of matching log entries in the window that breaches the threshold. Use 0 with the above operator to fire on any matching log.
     * @minimum 0
     * @maximum 2147483647
     */
    threshold_count: number
    /** Whether the alert fires when the count is above or below the threshold. */
    threshold_operator: ThresholdOperatorApi
    /** Time window in minutes over which logs are counted. */
    window_minutes: WindowMinutesEnumApi
}

export interface LogsPlatformAlertSourceConfigApi {
    /** The logs the alert counts: severityLevels, serviceNames, or a filterGroup of property filters. An enabled alert needs at least one. */
    filters: LogsAlertFiltersApi
    /** The bound the count is checked against. */
    condition: LogsPlatformAlertConditionApi
}

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type LogsPlatformAlertConfigurationCreateApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type LogsPlatformAlertConfigurationCreateApiAnnotations = { [key: string]: string }

/**
 * The settings of a new alert. Every one but source_config has a default, which is stored.
 */
export interface LogsPlatformAlertConfigurationCreateApi {
    /** Product whose data the alert evaluates. It cannot change after the create. */
    source_kind: LogsPlatformAlertConfigurationCreateApiSourceKind
    /**
     * Human-readable name of the alert. Defaults to 'Untitled alert'.
     * @maxLength 255
     */
    name?: string
    /** Whether the alert is evaluated on schedule. Defaults to true. */
    enabled?: boolean
    /** Settings for a logs alert. The bound the alert is evaluated against is under condition. */
    source_config: LogsPlatformAlertSourceConfigApi
    /** How the alert splits its results into instances. Defaults to mode single. */
    grouping?: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve. Defaults to resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. Defaults to null. */
    schedule_restriction?: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441. Defaults to 1.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods?: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods. Defaults to 1.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm?: number
    /**
     * Minimum minutes between notifications for the same alert. Defaults to 0.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes?: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. Defaults to true. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: LogsPlatformAlertConfigurationCreateApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: LogsPlatformAlertConfigurationCreateApiAnnotations
}

/**
 * Product whose data the alert evaluates. It cannot change after the create.
 */
export type MetricsPlatformAlertConfigurationCreateApiSourceKind =
    (typeof MetricsPlatformAlertConfigurationCreateApiSourceKind)[keyof typeof MetricsPlatformAlertConfigurationCreateApiSourceKind]

export const MetricsPlatformAlertConfigurationCreateApiSourceKind = {
    Metrics: 'metrics',
} as const

export type MetricsPlatformAlertConditionKindEnumApi =
    (typeof MetricsPlatformAlertConditionKindEnumApi)[keyof typeof MetricsPlatformAlertConditionKindEnumApi]

export const MetricsPlatformAlertConditionKindEnumApi = {
    Threshold: 'threshold',
    Present: 'present',
} as const

/**
 * How a series' value compares with `threshold`. Required for a threshold.
 */
export type MetricsPlatformAlertConditionApiOperator =
    | (typeof MetricsPlatformAlertConditionApiOperator)[keyof typeof MetricsPlatformAlertConditionApiOperator]
    | null

export const MetricsPlatformAlertConditionApiOperator = {
    Gt: 'gt',
    Gte: 'gte',
    Lt: 'lt',
    Lte: 'lte',
    Eq: 'eq',
    Ne: 'ne',
} as const

export interface MetricsPlatformAlertConditionApi {
    /** threshold compares each series' latest value with `threshold`. present fires for every series the query returns, for a query that already filters to the series in breach. */
    kind?: MetricsPlatformAlertConditionKindEnumApi
    /** How a series' value compares with `threshold`. Required for a threshold. */
    operator?: MetricsPlatformAlertConditionApiOperator
    /** The value a series is compared with. Required for a threshold. */
    threshold?: number | null
}

export interface MetricsPlatformAlertConfigApi {
    /**
     * A PromQL expression over this project's metrics. Each series it returns is one group. For a threshold condition, leave the comparison out of the expression.
     * @minLength 1
     * @maxLength 10000
     */
    query: string
    /** When a series is in breach. */
    condition: MetricsPlatformAlertConditionApi
}

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type MetricsPlatformAlertConfigurationCreateApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type MetricsPlatformAlertConfigurationCreateApiAnnotations = { [key: string]: string }

/**
 * The settings of a new alert. Every one but source_config has a default, which is stored.
 */
export interface MetricsPlatformAlertConfigurationCreateApi {
    /** Product whose data the alert evaluates. It cannot change after the create. */
    source_kind: MetricsPlatformAlertConfigurationCreateApiSourceKind
    /**
     * Human-readable name of the alert. Defaults to 'Untitled alert'.
     * @maxLength 255
     */
    name?: string
    /** Whether the alert is evaluated on schedule. Defaults to true. */
    enabled?: boolean
    /** Settings for a metrics alert. The bound the alert is evaluated against is under condition. */
    source_config: MetricsPlatformAlertConfigApi
    /** How the alert splits its results into instances. Defaults to mode single. */
    grouping?: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve. Defaults to resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. Defaults to null. */
    schedule_restriction?: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441. Defaults to 1.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods?: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods. Defaults to 1.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm?: number
    /**
     * Minimum minutes between notifications for the same alert. Defaults to 0.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes?: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. Defaults to true. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: MetricsPlatformAlertConfigurationCreateApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: MetricsPlatformAlertConfigurationCreateApiAnnotations
    /**
     * Minutes between scheduled checks. One of: 1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30, 60. Defaults to 1 on a create. An edit that leaves it out keeps the stored value.
     * @minimum 1
     */
    check_interval_minutes?: number
}

/**
 * Product whose data the alert evaluates. It cannot change after the create.
 */
export type TracesPlatformAlertConfigurationCreateApiSourceKind =
    (typeof TracesPlatformAlertConfigurationCreateApiSourceKind)[keyof typeof TracesPlatformAlertConfigurationCreateApiSourceKind]

export const TracesPlatformAlertConfigurationCreateApiSourceKind = {
    Traces: 'traces',
} as const

/**
 * The requests an alert measures, in the tracing scene's filter shape.
 */
export interface TracesAlertFiltersApi {
    /** Services whose requests the alert measures. */
    serviceNames?: string[]
    /** Span, span attribute and resource attribute filters, as the tracing scene sends. */
    filterGroup?: PropertyGroupFilterApi | null
}

export type MeasureEnumApi = (typeof MeasureEnumApi)[keyof typeof MeasureEnumApi]

export const MeasureEnumApi = {
    RequestCount: 'request_count',
    ErrorCount: 'error_count',
    ErrorRate: 'error_rate',
    Latency: 'latency',
} as const

/**
 * The latency percentile. Required for latency.
 */
export type TracesPlatformAlertConditionApiPercentile =
    | (typeof TracesPlatformAlertConditionApiPercentile)[keyof typeof TracesPlatformAlertConditionApiPercentile]
    | null

export const TracesPlatformAlertConditionApiPercentile = {
    Number50: 50,
    Number90: 90,
    Number95: 95,
    Number99: 99,
} as const

export type TracesAlertThresholdOperatorApi =
    (typeof TracesAlertThresholdOperatorApi)[keyof typeof TracesAlertThresholdOperatorApi]

export const TracesAlertThresholdOperatorApi = {
    Above: 'above',
    Below: 'below',
} as const

export interface TracesPlatformAlertConditionApi {
    /** What the alert measures over requests: their count, the count with an error status, the share with an error status, or a latency percentile. A request is a trace root, server or consumer span. */
    measure: MeasureEnumApi
    /** The latency percentile. Required for latency. */
    percentile?: TracesPlatformAlertConditionApiPercentile
    /**
     * The bound: a count for request_count and error_count, a fraction from 0 to 1 for error_rate, milliseconds for latency.
     * @minimum 0
     */
    threshold: number
    /** Whether the alert fires above or below it. */
    threshold_operator: TracesAlertThresholdOperatorApi
    /** Time window in minutes that each check measures. */
    window_minutes: WindowMinutesEnumApi
}

export interface TracesPlatformAlertConfigApi {
    /** The requests the alert measures. */
    filters?: TracesAlertFiltersApi
    /** The bound the measure is checked against. */
    condition: TracesPlatformAlertConditionApi
}

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type TracesPlatformAlertConfigurationCreateApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type TracesPlatformAlertConfigurationCreateApiAnnotations = { [key: string]: string }

/**
 * The settings of a new alert. Every one but source_config has a default, which is stored.
 */
export interface TracesPlatformAlertConfigurationCreateApi {
    /** Product whose data the alert evaluates. It cannot change after the create. */
    source_kind: TracesPlatformAlertConfigurationCreateApiSourceKind
    /**
     * Human-readable name of the alert. Defaults to 'Untitled alert'.
     * @maxLength 255
     */
    name?: string
    /** Whether the alert is evaluated on schedule. Defaults to true. */
    enabled?: boolean
    /** Settings for a traces alert. The bound the alert is evaluated against is under condition. */
    source_config: TracesPlatformAlertConfigApi
    /** How the alert splits its results into instances. Defaults to mode single. */
    grouping?: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve. Defaults to resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. Defaults to null. */
    schedule_restriction?: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441. Defaults to 1.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods?: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods. Defaults to 1.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm?: number
    /**
     * Minimum minutes between notifications for the same alert. Defaults to 0.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes?: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. Defaults to true. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: TracesPlatformAlertConfigurationCreateApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: TracesPlatformAlertConfigurationCreateApiAnnotations
}

/**
 * Product whose data the alert evaluates. It cannot change after the create.
 */
export type WarehouseDestinationPlatformAlertConfigurationCreateApiSourceKind =
    (typeof WarehouseDestinationPlatformAlertConfigurationCreateApiSourceKind)[keyof typeof WarehouseDestinationPlatformAlertConfigurationCreateApiSourceKind]

export const WarehouseDestinationPlatformAlertConfigurationCreateApiSourceKind = {
    WarehouseDestination: 'warehouse_destination',
} as const

export interface WarehouseDestinationAlertConfigApi {
    /**
     * Warehouse destinations the alert watches. Empty watches every destination in the project, including destinations added later. The grouping must be by_result_labels with keys [destination_id].
     * @maxItems 100
     */
    destination_ids?: string[]
    /** Whether project members who get data pipeline error emails also get an email when this alert fires or resolves. */
    email_project_members?: boolean
}

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type WarehouseDestinationPlatformAlertConfigurationCreateApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type WarehouseDestinationPlatformAlertConfigurationCreateApiAnnotations = { [key: string]: string }

/**
 * The settings of a new alert. Every one but source_config has a default, which is stored.
 */
export interface WarehouseDestinationPlatformAlertConfigurationCreateApi {
    /** Product whose data the alert evaluates. It cannot change after the create. */
    source_kind: WarehouseDestinationPlatformAlertConfigurationCreateApiSourceKind
    /**
     * Human-readable name of the alert. Defaults to 'Untitled alert'.
     * @maxLength 255
     */
    name?: string
    /** Whether the alert is evaluated on schedule. Defaults to true. */
    enabled?: boolean
    /** Settings for a warehouse_destination alert. The bound the alert is evaluated against is under condition. */
    source_config: WarehouseDestinationAlertConfigApi
    /** How the alert splits its results into instances. Defaults to mode single. */
    grouping?: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve. Defaults to resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. Defaults to null. */
    schedule_restriction?: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441. Defaults to 1.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods?: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods. Defaults to 1.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm?: number
    /**
     * Minimum minutes between notifications for the same alert. Defaults to 0.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes?: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. Defaults to true. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: WarehouseDestinationPlatformAlertConfigurationCreateApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: WarehouseDestinationPlatformAlertConfigurationCreateApiAnnotations
}

/**
 * Product whose data the alert evaluates. It cannot change after the create.
 */
export type WarehouseSourcePlatformAlertConfigurationCreateApiSourceKind =
    (typeof WarehouseSourcePlatformAlertConfigurationCreateApiSourceKind)[keyof typeof WarehouseSourcePlatformAlertConfigurationCreateApiSourceKind]

export const WarehouseSourcePlatformAlertConfigurationCreateApiSourceKind = {
    WarehouseSource: 'warehouse_source',
} as const

export type WarehouseAlertGroupByEnumApi =
    (typeof WarehouseAlertGroupByEnumApi)[keyof typeof WarehouseAlertGroupByEnumApi]

export const WarehouseAlertGroupByEnumApi = {
    Schema: 'schema',
    Source: 'source',
} as const

export interface WarehouseSourceAlertConfigApi {
    /**
     * Warehouse sources the alert watches. Empty watches every source in the project, including sources added later.
     * @maxItems 100
     */
    source_ids?: string[]
    /** schema keeps one alert instance, and sends one message, per failing table. source keeps one per source, whatever number of its tables fail. The grouping must be by_result_labels with keys [schema_id] or [source_id] to match. */
    group_by?: WarehouseAlertGroupByEnumApi
    /** Whether a table that stops syncing at the project's billing limit also fires the alert. */
    include_billing_limits?: boolean
    /** Whether project members who get data pipeline error emails also get an email when this alert fires or resolves. */
    email_project_members?: boolean
}

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type WarehouseSourcePlatformAlertConfigurationCreateApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type WarehouseSourcePlatformAlertConfigurationCreateApiAnnotations = { [key: string]: string }

/**
 * The settings of a new alert. Every one but source_config has a default, which is stored.
 */
export interface WarehouseSourcePlatformAlertConfigurationCreateApi {
    /** Product whose data the alert evaluates. It cannot change after the create. */
    source_kind: WarehouseSourcePlatformAlertConfigurationCreateApiSourceKind
    /**
     * Human-readable name of the alert. Defaults to 'Untitled alert'.
     * @maxLength 255
     */
    name?: string
    /** Whether the alert is evaluated on schedule. Defaults to true. */
    enabled?: boolean
    /** Settings for a warehouse_source alert. The bound the alert is evaluated against is under condition. */
    source_config: WarehouseSourceAlertConfigApi
    /** How the alert splits its results into instances. Defaults to mode single. */
    grouping?: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve. Defaults to resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. Defaults to null. */
    schedule_restriction?: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441. Defaults to 1.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods?: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods. Defaults to 1.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm?: number
    /**
     * Minimum minutes between notifications for the same alert. Defaults to 0.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes?: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. Defaults to true. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: WarehouseSourcePlatformAlertConfigurationCreateApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: WarehouseSourcePlatformAlertConfigurationCreateApiAnnotations
}

export type PlatformAlertConfigurationCreateApi =
    | ErrorTrackingPlatformAlertConfigurationCreateApi
    | LogsPlatformAlertConfigurationCreateApi
    | MetricsPlatformAlertConfigurationCreateApi
    | TracesPlatformAlertConfigurationCreateApi
    | WarehouseDestinationPlatformAlertConfigurationCreateApi
    | WarehouseSourcePlatformAlertConfigurationCreateApi

/**
 * Product whose data the alert evaluates. It cannot change, so it must match the stored value.
 */
export type ErrorTrackingPlatformAlertConfigurationEditApiSourceKind =
    (typeof ErrorTrackingPlatformAlertConfigurationEditApiSourceKind)[keyof typeof ErrorTrackingPlatformAlertConfigurationEditApiSourceKind]

export const ErrorTrackingPlatformAlertConfigurationEditApiSourceKind = {
    ErrorTracking: 'error_tracking',
} as const

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type ErrorTrackingPlatformAlertConfigurationEditApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type ErrorTrackingPlatformAlertConfigurationEditApiAnnotations = { [key: string]: string }

/**
 * The settings an edit can change. Each source kind subclasses it with a typed `source_config`.
 */
export interface ErrorTrackingPlatformAlertConfigurationEditApi {
    /** Product whose data the alert evaluates. It cannot change, so it must match the stored value. */
    source_kind: ErrorTrackingPlatformAlertConfigurationEditApiSourceKind
    /**
     * Human-readable name of the alert.
     * @maxLength 255
     */
    name: string
    /** Whether the alert is evaluated on schedule. */
    enabled: boolean
    /** Settings for a error_tracking alert. The bound the alert is evaluated against is under condition. */
    source_config: ErrorTrackingPlatformAlertConfigApi
    /** How the alert splits its results into instances. */
    grouping: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. */
    schedule_restriction: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm: number
    /**
     * Minimum minutes between notifications for the same alert.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: ErrorTrackingPlatformAlertConfigurationEditApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: ErrorTrackingPlatformAlertConfigurationEditApiAnnotations
}

/**
 * Product whose data the alert evaluates. It cannot change, so it must match the stored value.
 */
export type InsightPlatformAlertConfigurationEditApiSourceKind =
    (typeof InsightPlatformAlertConfigurationEditApiSourceKind)[keyof typeof InsightPlatformAlertConfigurationEditApiSourceKind]

export const InsightPlatformAlertConfigurationEditApiSourceKind = {
    Insight: 'insight',
} as const

export interface InsightsThresholdBoundsApi {
    /** Alert fires when the value drops below this number. */
    lower?: number | null
    /** Alert fires when the value exceeds this number. */
    upper?: number | null
}

export type InsightThresholdTypeApi = (typeof InsightThresholdTypeApi)[keyof typeof InsightThresholdTypeApi]

export const InsightThresholdTypeApi = {
    Absolute: 'absolute',
    Percentage: 'percentage',
} as const

export interface InsightThresholdApi {
    bounds?: InsightsThresholdBoundsApi | null
    /** Whether bounds are compared as absolute values or as percentage change from the previous interval. */
    type: InsightThresholdTypeApi
}

export type AlertConditionTypeApi = (typeof AlertConditionTypeApi)[keyof typeof AlertConditionTypeApi]

export const AlertConditionTypeApi = {
    AbsoluteValue: 'absolute_value',
    RelativeIncrease: 'relative_increase',
    RelativeDecrease: 'relative_decrease',
} as const

export interface AlertConditionApi {
    type: AlertConditionTypeApi
}

/**
 * The anomaly detector the alert uses in place of its threshold, or null for a threshold alert. It can't change through this API.
 */
export type InsightPlatformAlertConditionApiDetector = { [key: string]: unknown } | null

export interface InsightPlatformAlertConditionApi {
    /** The bounds the insight's value is checked against, absolute or as a percentage change. */
    threshold: InsightThresholdApi | null
    /** How the value is compared: as it is, or as an increase or decrease from the previous interval. */
    comparison: AlertConditionApi
    /**
     * The threshold's name, shown with its bounds on the insight.
     * @maxLength 255
     */
    threshold_name?: string
    /** The anomaly detector the alert uses in place of its threshold, or null for a threshold alert. It can't change through this API. */
    detector?: InsightPlatformAlertConditionApiDetector
}

export type InsightPlatformAlertSourceConfigInvestigationInconclusiveActionEnumApi =
    (typeof InsightPlatformAlertSourceConfigInvestigationInconclusiveActionEnumApi)[keyof typeof InsightPlatformAlertSourceConfigInvestigationInconclusiveActionEnumApi]

export const InsightPlatformAlertSourceConfigInvestigationInconclusiveActionEnumApi = {
    Notify: 'notify',
    Suppress: 'suppress',
} as const

/**
 * Which part of the insight the alert reads, such as the series and whether the current interval counts. It can't change through this API.
 */
export type InsightPlatformAlertSourceConfigApiConfig = { [key: string]: unknown } | null

export interface InsightPlatformAlertSourceConfigApi {
    /** The insight the alert checks. It cannot change through this API. */
    insight_id: number
    /** The bound the insight's value is checked against. */
    condition: InsightPlatformAlertConditionApi
    /** Which part of the insight the alert reads, such as the series and whether the current interval counts. It can't change through this API. */
    config?: InsightPlatformAlertSourceConfigApiConfig
    /** Whether checks skip Saturdays and Sundays. It can't change through this API. */
    skip_weekend?: boolean
    /**
     * How many of the most recent intervals a check leaves out, so late data can arrive. It can't change through this API.
     * @minimum 0
     */
    evaluation_delay_intervals?: number
    /** Whether an AI agent investigates each firing of an anomaly alert. It can't change through this API. */
    investigation_agent_enabled?: boolean
    /** Whether a firing waits for the agent's verdict, and is dropped when the agent calls it a false positive. It can't change through this API. */
    investigation_gates_notifications?: boolean
    /** What a waiting firing does when the agent's verdict is inconclusive. It can't change through this API. */
    investigation_inconclusive_action?: InsightPlatformAlertSourceConfigInvestigationInconclusiveActionEnumApi
}

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type InsightPlatformAlertConfigurationEditApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type InsightPlatformAlertConfigurationEditApiAnnotations = { [key: string]: string }

/**
 * The settings an edit can change. Each source kind subclasses it with a typed `source_config`.
 */
export interface InsightPlatformAlertConfigurationEditApi {
    /** Product whose data the alert evaluates. It cannot change, so it must match the stored value. */
    source_kind: InsightPlatformAlertConfigurationEditApiSourceKind
    /**
     * Human-readable name of the alert.
     * @maxLength 255
     */
    name: string
    /** Whether the alert is evaluated on schedule. */
    enabled: boolean
    /** Settings for a insight alert. The bound the alert is evaluated against is under condition. */
    source_config: InsightPlatformAlertSourceConfigApi
    /** How the alert splits its results into instances. */
    grouping: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. */
    schedule_restriction: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm: number
    /**
     * Minimum minutes between notifications for the same alert.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: InsightPlatformAlertConfigurationEditApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: InsightPlatformAlertConfigurationEditApiAnnotations
}

/**
 * Product whose data the alert evaluates. It cannot change, so it must match the stored value.
 */
export type LogsPlatformAlertConfigurationEditApiSourceKind =
    (typeof LogsPlatformAlertConfigurationEditApiSourceKind)[keyof typeof LogsPlatformAlertConfigurationEditApiSourceKind]

export const LogsPlatformAlertConfigurationEditApiSourceKind = {
    Logs: 'logs',
} as const

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type LogsPlatformAlertConfigurationEditApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type LogsPlatformAlertConfigurationEditApiAnnotations = { [key: string]: string }

/**
 * The settings an edit can change. Each source kind subclasses it with a typed `source_config`.
 */
export interface LogsPlatformAlertConfigurationEditApi {
    /** Product whose data the alert evaluates. It cannot change, so it must match the stored value. */
    source_kind: LogsPlatformAlertConfigurationEditApiSourceKind
    /**
     * Human-readable name of the alert.
     * @maxLength 255
     */
    name: string
    /** Whether the alert is evaluated on schedule. */
    enabled: boolean
    /** Settings for a logs alert. The bound the alert is evaluated against is under condition. */
    source_config: LogsPlatformAlertSourceConfigApi
    /** How the alert splits its results into instances. */
    grouping: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. */
    schedule_restriction: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm: number
    /**
     * Minimum minutes between notifications for the same alert.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: LogsPlatformAlertConfigurationEditApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: LogsPlatformAlertConfigurationEditApiAnnotations
}

/**
 * Product whose data the alert evaluates. It cannot change, so it must match the stored value.
 */
export type MetricsPlatformAlertConfigurationEditApiSourceKind =
    (typeof MetricsPlatformAlertConfigurationEditApiSourceKind)[keyof typeof MetricsPlatformAlertConfigurationEditApiSourceKind]

export const MetricsPlatformAlertConfigurationEditApiSourceKind = {
    Metrics: 'metrics',
} as const

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type MetricsPlatformAlertConfigurationEditApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type MetricsPlatformAlertConfigurationEditApiAnnotations = { [key: string]: string }

/**
 * The settings an edit can change. Each source kind subclasses it with a typed `source_config`.
 */
export interface MetricsPlatformAlertConfigurationEditApi {
    /** Product whose data the alert evaluates. It cannot change, so it must match the stored value. */
    source_kind: MetricsPlatformAlertConfigurationEditApiSourceKind
    /**
     * Human-readable name of the alert.
     * @maxLength 255
     */
    name: string
    /** Whether the alert is evaluated on schedule. */
    enabled: boolean
    /** Settings for a metrics alert. The bound the alert is evaluated against is under condition. */
    source_config: MetricsPlatformAlertConfigApi
    /** How the alert splits its results into instances. */
    grouping: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. */
    schedule_restriction: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm: number
    /**
     * Minimum minutes between notifications for the same alert.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: MetricsPlatformAlertConfigurationEditApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: MetricsPlatformAlertConfigurationEditApiAnnotations
    /**
     * Minutes between scheduled checks. One of: 1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30, 60. Defaults to 1 on a create. An edit that leaves it out keeps the stored value.
     * @minimum 1
     */
    check_interval_minutes?: number
}

/**
 * Product whose data the alert evaluates. It cannot change, so it must match the stored value.
 */
export type TracesPlatformAlertConfigurationEditApiSourceKind =
    (typeof TracesPlatformAlertConfigurationEditApiSourceKind)[keyof typeof TracesPlatformAlertConfigurationEditApiSourceKind]

export const TracesPlatformAlertConfigurationEditApiSourceKind = {
    Traces: 'traces',
} as const

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type TracesPlatformAlertConfigurationEditApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type TracesPlatformAlertConfigurationEditApiAnnotations = { [key: string]: string }

/**
 * The settings an edit can change. Each source kind subclasses it with a typed `source_config`.
 */
export interface TracesPlatformAlertConfigurationEditApi {
    /** Product whose data the alert evaluates. It cannot change, so it must match the stored value. */
    source_kind: TracesPlatformAlertConfigurationEditApiSourceKind
    /**
     * Human-readable name of the alert.
     * @maxLength 255
     */
    name: string
    /** Whether the alert is evaluated on schedule. */
    enabled: boolean
    /** Settings for a traces alert. The bound the alert is evaluated against is under condition. */
    source_config: TracesPlatformAlertConfigApi
    /** How the alert splits its results into instances. */
    grouping: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. */
    schedule_restriction: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm: number
    /**
     * Minimum minutes between notifications for the same alert.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: TracesPlatformAlertConfigurationEditApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: TracesPlatformAlertConfigurationEditApiAnnotations
}

/**
 * Product whose data the alert evaluates. It cannot change, so it must match the stored value.
 */
export type WarehouseDestinationPlatformAlertConfigurationEditApiSourceKind =
    (typeof WarehouseDestinationPlatformAlertConfigurationEditApiSourceKind)[keyof typeof WarehouseDestinationPlatformAlertConfigurationEditApiSourceKind]

export const WarehouseDestinationPlatformAlertConfigurationEditApiSourceKind = {
    WarehouseDestination: 'warehouse_destination',
} as const

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type WarehouseDestinationPlatformAlertConfigurationEditApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type WarehouseDestinationPlatformAlertConfigurationEditApiAnnotations = { [key: string]: string }

/**
 * The settings an edit can change. Each source kind subclasses it with a typed `source_config`.
 */
export interface WarehouseDestinationPlatformAlertConfigurationEditApi {
    /** Product whose data the alert evaluates. It cannot change, so it must match the stored value. */
    source_kind: WarehouseDestinationPlatformAlertConfigurationEditApiSourceKind
    /**
     * Human-readable name of the alert.
     * @maxLength 255
     */
    name: string
    /** Whether the alert is evaluated on schedule. */
    enabled: boolean
    /** Settings for a warehouse_destination alert. The bound the alert is evaluated against is under condition. */
    source_config: WarehouseDestinationAlertConfigApi
    /** How the alert splits its results into instances. */
    grouping: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. */
    schedule_restriction: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm: number
    /**
     * Minimum minutes between notifications for the same alert.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: WarehouseDestinationPlatformAlertConfigurationEditApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: WarehouseDestinationPlatformAlertConfigurationEditApiAnnotations
}

/**
 * Product whose data the alert evaluates. It cannot change, so it must match the stored value.
 */
export type WarehouseSourcePlatformAlertConfigurationEditApiSourceKind =
    (typeof WarehouseSourcePlatformAlertConfigurationEditApiSourceKind)[keyof typeof WarehouseSourcePlatformAlertConfigurationEditApiSourceKind]

export const WarehouseSourcePlatformAlertConfigurationEditApiSourceKind = {
    WarehouseSource: 'warehouse_source',
} as const

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type WarehouseSourcePlatformAlertConfigurationEditApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type WarehouseSourcePlatformAlertConfigurationEditApiAnnotations = { [key: string]: string }

/**
 * The settings an edit can change. Each source kind subclasses it with a typed `source_config`.
 */
export interface WarehouseSourcePlatformAlertConfigurationEditApi {
    /** Product whose data the alert evaluates. It cannot change, so it must match the stored value. */
    source_kind: WarehouseSourcePlatformAlertConfigurationEditApiSourceKind
    /**
     * Human-readable name of the alert.
     * @maxLength 255
     */
    name: string
    /** Whether the alert is evaluated on schedule. */
    enabled: boolean
    /** Settings for a warehouse_source alert. The bound the alert is evaluated against is under condition. */
    source_config: WarehouseSourceAlertConfigApi
    /** How the alert splits its results into instances. */
    grouping: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. */
    schedule_restriction: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm: number
    /**
     * Minimum minutes between notifications for the same alert.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: WarehouseSourcePlatformAlertConfigurationEditApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: WarehouseSourcePlatformAlertConfigurationEditApiAnnotations
}

export type PlatformAlertConfigurationEditApi =
    | ErrorTrackingPlatformAlertConfigurationEditApi
    | InsightPlatformAlertConfigurationEditApi
    | LogsPlatformAlertConfigurationEditApi
    | MetricsPlatformAlertConfigurationEditApi
    | TracesPlatformAlertConfigurationEditApi
    | WarehouseDestinationPlatformAlertConfigurationEditApi
    | WarehouseSourcePlatformAlertConfigurationEditApi

/**
 * Product whose data the alert evaluates. It cannot change, so it must match the stored value.
 */
export type PatchedErrorTrackingPlatformAlertConfigurationEditApiSourceKind =
    (typeof PatchedErrorTrackingPlatformAlertConfigurationEditApiSourceKind)[keyof typeof PatchedErrorTrackingPlatformAlertConfigurationEditApiSourceKind]

export const PatchedErrorTrackingPlatformAlertConfigurationEditApiSourceKind = {
    ErrorTracking: 'error_tracking',
} as const

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type PatchedErrorTrackingPlatformAlertConfigurationEditApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type PatchedErrorTrackingPlatformAlertConfigurationEditApiAnnotations = { [key: string]: string }

/**
 * The settings an edit can change. Each source kind subclasses it with a typed `source_config`.
 */
export interface PatchedErrorTrackingPlatformAlertConfigurationEditApi {
    /** Product whose data the alert evaluates. It cannot change, so it must match the stored value. */
    source_kind: PatchedErrorTrackingPlatformAlertConfigurationEditApiSourceKind
    /**
     * Human-readable name of the alert.
     * @maxLength 255
     */
    name?: string
    /** Whether the alert is evaluated on schedule. */
    enabled?: boolean
    /** Settings for a error_tracking alert. The bound the alert is evaluated against is under condition. */
    source_config?: ErrorTrackingPlatformAlertConfigApi
    /** How the alert splits its results into instances. */
    grouping?: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. */
    schedule_restriction?: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods?: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm?: number
    /**
     * Minimum minutes between notifications for the same alert.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes?: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: PatchedErrorTrackingPlatformAlertConfigurationEditApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: PatchedErrorTrackingPlatformAlertConfigurationEditApiAnnotations
}

/**
 * Product whose data the alert evaluates. It cannot change, so it must match the stored value.
 */
export type PatchedInsightPlatformAlertConfigurationEditApiSourceKind =
    (typeof PatchedInsightPlatformAlertConfigurationEditApiSourceKind)[keyof typeof PatchedInsightPlatformAlertConfigurationEditApiSourceKind]

export const PatchedInsightPlatformAlertConfigurationEditApiSourceKind = {
    Insight: 'insight',
} as const

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type PatchedInsightPlatformAlertConfigurationEditApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type PatchedInsightPlatformAlertConfigurationEditApiAnnotations = { [key: string]: string }

/**
 * The settings an edit can change. Each source kind subclasses it with a typed `source_config`.
 */
export interface PatchedInsightPlatformAlertConfigurationEditApi {
    /** Product whose data the alert evaluates. It cannot change, so it must match the stored value. */
    source_kind: PatchedInsightPlatformAlertConfigurationEditApiSourceKind
    /**
     * Human-readable name of the alert.
     * @maxLength 255
     */
    name?: string
    /** Whether the alert is evaluated on schedule. */
    enabled?: boolean
    /** Settings for a insight alert. The bound the alert is evaluated against is under condition. */
    source_config?: InsightPlatformAlertSourceConfigApi
    /** How the alert splits its results into instances. */
    grouping?: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. */
    schedule_restriction?: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods?: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm?: number
    /**
     * Minimum minutes between notifications for the same alert.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes?: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: PatchedInsightPlatformAlertConfigurationEditApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: PatchedInsightPlatformAlertConfigurationEditApiAnnotations
}

/**
 * Product whose data the alert evaluates. It cannot change, so it must match the stored value.
 */
export type PatchedLogsPlatformAlertConfigurationEditApiSourceKind =
    (typeof PatchedLogsPlatformAlertConfigurationEditApiSourceKind)[keyof typeof PatchedLogsPlatformAlertConfigurationEditApiSourceKind]

export const PatchedLogsPlatformAlertConfigurationEditApiSourceKind = {
    Logs: 'logs',
} as const

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type PatchedLogsPlatformAlertConfigurationEditApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type PatchedLogsPlatformAlertConfigurationEditApiAnnotations = { [key: string]: string }

/**
 * The settings an edit can change. Each source kind subclasses it with a typed `source_config`.
 */
export interface PatchedLogsPlatformAlertConfigurationEditApi {
    /** Product whose data the alert evaluates. It cannot change, so it must match the stored value. */
    source_kind: PatchedLogsPlatformAlertConfigurationEditApiSourceKind
    /**
     * Human-readable name of the alert.
     * @maxLength 255
     */
    name?: string
    /** Whether the alert is evaluated on schedule. */
    enabled?: boolean
    /** Settings for a logs alert. The bound the alert is evaluated against is under condition. */
    source_config?: LogsPlatformAlertSourceConfigApi
    /** How the alert splits its results into instances. */
    grouping?: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. */
    schedule_restriction?: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods?: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm?: number
    /**
     * Minimum minutes between notifications for the same alert.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes?: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: PatchedLogsPlatformAlertConfigurationEditApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: PatchedLogsPlatformAlertConfigurationEditApiAnnotations
}

/**
 * Product whose data the alert evaluates. It cannot change, so it must match the stored value.
 */
export type PatchedMetricsPlatformAlertConfigurationEditApiSourceKind =
    (typeof PatchedMetricsPlatformAlertConfigurationEditApiSourceKind)[keyof typeof PatchedMetricsPlatformAlertConfigurationEditApiSourceKind]

export const PatchedMetricsPlatformAlertConfigurationEditApiSourceKind = {
    Metrics: 'metrics',
} as const

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type PatchedMetricsPlatformAlertConfigurationEditApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type PatchedMetricsPlatformAlertConfigurationEditApiAnnotations = { [key: string]: string }

/**
 * The settings an edit can change. Each source kind subclasses it with a typed `source_config`.
 */
export interface PatchedMetricsPlatformAlertConfigurationEditApi {
    /** Product whose data the alert evaluates. It cannot change, so it must match the stored value. */
    source_kind: PatchedMetricsPlatformAlertConfigurationEditApiSourceKind
    /**
     * Human-readable name of the alert.
     * @maxLength 255
     */
    name?: string
    /** Whether the alert is evaluated on schedule. */
    enabled?: boolean
    /** Settings for a metrics alert. The bound the alert is evaluated against is under condition. */
    source_config?: MetricsPlatformAlertConfigApi
    /** How the alert splits its results into instances. */
    grouping?: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. */
    schedule_restriction?: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods?: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm?: number
    /**
     * Minimum minutes between notifications for the same alert.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes?: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: PatchedMetricsPlatformAlertConfigurationEditApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: PatchedMetricsPlatformAlertConfigurationEditApiAnnotations
    /**
     * Minutes between scheduled checks. One of: 1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30, 60. Defaults to 1 on a create. An edit that leaves it out keeps the stored value.
     * @minimum 1
     */
    check_interval_minutes?: number
}

/**
 * Product whose data the alert evaluates. It cannot change, so it must match the stored value.
 */
export type PatchedTracesPlatformAlertConfigurationEditApiSourceKind =
    (typeof PatchedTracesPlatformAlertConfigurationEditApiSourceKind)[keyof typeof PatchedTracesPlatformAlertConfigurationEditApiSourceKind]

export const PatchedTracesPlatformAlertConfigurationEditApiSourceKind = {
    Traces: 'traces',
} as const

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type PatchedTracesPlatformAlertConfigurationEditApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type PatchedTracesPlatformAlertConfigurationEditApiAnnotations = { [key: string]: string }

/**
 * The settings an edit can change. Each source kind subclasses it with a typed `source_config`.
 */
export interface PatchedTracesPlatformAlertConfigurationEditApi {
    /** Product whose data the alert evaluates. It cannot change, so it must match the stored value. */
    source_kind: PatchedTracesPlatformAlertConfigurationEditApiSourceKind
    /**
     * Human-readable name of the alert.
     * @maxLength 255
     */
    name?: string
    /** Whether the alert is evaluated on schedule. */
    enabled?: boolean
    /** Settings for a traces alert. The bound the alert is evaluated against is under condition. */
    source_config?: TracesPlatformAlertConfigApi
    /** How the alert splits its results into instances. */
    grouping?: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. */
    schedule_restriction?: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods?: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm?: number
    /**
     * Minimum minutes between notifications for the same alert.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes?: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: PatchedTracesPlatformAlertConfigurationEditApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: PatchedTracesPlatformAlertConfigurationEditApiAnnotations
}

/**
 * Product whose data the alert evaluates. It cannot change, so it must match the stored value.
 */
export type PatchedWarehouseDestinationPlatformAlertConfigurationEditApiSourceKind =
    (typeof PatchedWarehouseDestinationPlatformAlertConfigurationEditApiSourceKind)[keyof typeof PatchedWarehouseDestinationPlatformAlertConfigurationEditApiSourceKind]

export const PatchedWarehouseDestinationPlatformAlertConfigurationEditApiSourceKind = {
    WarehouseDestination: 'warehouse_destination',
} as const

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type PatchedWarehouseDestinationPlatformAlertConfigurationEditApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type PatchedWarehouseDestinationPlatformAlertConfigurationEditApiAnnotations = { [key: string]: string }

/**
 * The settings an edit can change. Each source kind subclasses it with a typed `source_config`.
 */
export interface PatchedWarehouseDestinationPlatformAlertConfigurationEditApi {
    /** Product whose data the alert evaluates. It cannot change, so it must match the stored value. */
    source_kind: PatchedWarehouseDestinationPlatformAlertConfigurationEditApiSourceKind
    /**
     * Human-readable name of the alert.
     * @maxLength 255
     */
    name?: string
    /** Whether the alert is evaluated on schedule. */
    enabled?: boolean
    /** Settings for a warehouse_destination alert. The bound the alert is evaluated against is under condition. */
    source_config?: WarehouseDestinationAlertConfigApi
    /** How the alert splits its results into instances. */
    grouping?: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. */
    schedule_restriction?: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods?: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm?: number
    /**
     * Minimum minutes between notifications for the same alert.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes?: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: PatchedWarehouseDestinationPlatformAlertConfigurationEditApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: PatchedWarehouseDestinationPlatformAlertConfigurationEditApiAnnotations
}

/**
 * Product whose data the alert evaluates. It cannot change, so it must match the stored value.
 */
export type PatchedWarehouseSourcePlatformAlertConfigurationEditApiSourceKind =
    (typeof PatchedWarehouseSourcePlatformAlertConfigurationEditApiSourceKind)[keyof typeof PatchedWarehouseSourcePlatformAlertConfigurationEditApiSourceKind]

export const PatchedWarehouseSourcePlatformAlertConfigurationEditApiSourceKind = {
    WarehouseSource: 'warehouse_source',
} as const

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.
 */
export type PatchedWarehouseSourcePlatformAlertConfigurationEditApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://.
 */
export type PatchedWarehouseSourcePlatformAlertConfigurationEditApiAnnotations = { [key: string]: string }

/**
 * The settings an edit can change. Each source kind subclasses it with a typed `source_config`.
 */
export interface PatchedWarehouseSourcePlatformAlertConfigurationEditApi {
    /** Product whose data the alert evaluates. It cannot change, so it must match the stored value. */
    source_kind: PatchedWarehouseSourcePlatformAlertConfigurationEditApiSourceKind
    /**
     * Human-readable name of the alert.
     * @maxLength 255
     */
    name?: string
    /** Whether the alert is evaluated on schedule. */
    enabled?: boolean
    /** Settings for a warehouse_source alert. The bound the alert is evaluated against is under condition. */
    source_config?: WarehouseSourceAlertConfigApi
    /** How the alert splits its results into instances. */
    grouping?: GroupingApi
    /** What a group means once the source is sure the check did not return it. resolve counts it as not breaching. keep_last_state keeps the group's state until its data returns. breaching counts it as breaching, which suits a heartbeat alert, and needs an ungrouped alert. no_data moves the group to the no_data state, and notify_no_data also sends one notification when it does. A group that was firing keeps its incident open while it has no data. Metrics alerts accept every option, and other source kinds accept only resolve.
     *
     * * `resolve` - Resolve
     * * `keep_last_state` - Keep last state
     * * `breaching` - Breaching
     * * `no_data` - No data
     * * `notify_no_data` - No data, and notify */
    on_missing_data?: OnMissingDataEnumApi
    /** Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. */
    schedule_restriction?: AlertScheduleRestrictionApi | null
    /**
     * Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.
     * @minimum 1
     * @maximum 1441
     */
    evaluation_periods?: number
    /**
     * Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.
     * @minimum 1
     * @maximum 1441
     */
    datapoints_to_alarm?: number
    /**
     * Minimum minutes between notifications for the same alert.
     * @minimum 0
     * @maximum 2147483647
     */
    cooldown_minutes?: number
    /** False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. */
    send_resolved?: boolean
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. */
    labels?: PatchedWarehouseSourcePlatformAlertConfigurationEditApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. */
    annotations?: PatchedWarehouseSourcePlatformAlertConfigurationEditApiAnnotations
}

export type PatchedPlatformAlertConfigurationEditApi =
    | PatchedErrorTrackingPlatformAlertConfigurationEditApi
    | PatchedInsightPlatformAlertConfigurationEditApi
    | PatchedLogsPlatformAlertConfigurationEditApi
    | PatchedMetricsPlatformAlertConfigurationEditApi
    | PatchedTracesPlatformAlertConfigurationEditApi
    | PatchedWarehouseDestinationPlatformAlertConfigurationEditApi
    | PatchedWarehouseSourcePlatformAlertConfigurationEditApi

/**
 * * `slack` - Slack
 * * `webhook` - Webhook
 * * `teams` - Microsoft Teams
 * * `discord` - Discord
 * * `pagerduty` - PagerDuty
 */
export type PlatformAlertDestinationTypeEnumApi =
    (typeof PlatformAlertDestinationTypeEnumApi)[keyof typeof PlatformAlertDestinationTypeEnumApi]

export const PlatformAlertDestinationTypeEnumApi = {
    Slack: 'slack',
    Webhook: 'webhook',
    Teams: 'teams',
    Discord: 'discord',
    Pagerduty: 'pagerduty',
} as const

export interface PlatformAlertDestinationApi {
    /** ID of the destination. Send it to the delete endpoint to remove it. */
    id: string
    /** Notification destination type.
     *
     * * `slack` - Slack
     * * `webhook` - Webhook
     * * `teams` - Microsoft Teams
     * * `discord` - Discord
     * * `pagerduty` - PagerDuty */
    type: PlatformAlertDestinationTypeEnumApi
    /** Whether the destination is sent to. */
    enabled: boolean
    /** The alert transitions the destination hears about. A PagerDuty destination hears the incident trigger and resolve of every firing. */
    event_kinds: PlatformAlertDestinationEventKindEnumApi[]
    /** Integration ID of the Slack workspace. Set when type=slack. */
    slack_workspace_id?: number
    /** Slack channel ID. Set when type=slack. */
    slack_channel_id?: string
    /** Human-readable Slack channel name. Set when type=slack. */
    slack_channel_name?: string
    /** Webhook endpoint reduced to scheme and host. The path, query and userinfo carry the secret. */
    webhook_url?: string
    /** PagerDuty integration key reduced to its last four characters. */
    pagerduty_routing_key?: string
    /** Severity of the PagerDuty incident.
     *
     * * `critical` - critical
     * * `error` - error
     * * `warning` - warning
     * * `info` - info */
    pagerduty_severity?: PagerDutySeverityEnumApi
    /** PagerDuty service region the events go to.
     *
     * * `us` - us
     * * `eu` - eu */
    pagerduty_region?: PagerDutyRegionEnumApi
}

export interface PlatformAlertCreateDestinationApi {
    /** Notification destination type.
     *
     * * `slack` - Slack
     * * `webhook` - Webhook
     * * `teams` - Microsoft Teams
     * * `discord` - Discord
     * * `pagerduty` - PagerDuty */
    type: PlatformAlertDestinationTypeEnumApi
    /** Integration ID for the Slack workspace. Required when type=slack. */
    slack_workspace_id?: number
    /** Slack channel ID. Required when type=slack. */
    slack_channel_id?: string
    /** Human-readable channel name for display. */
    slack_channel_name?: string
    /** HTTPS endpoint to post to. Required for webhook, teams and discord. */
    webhook_url?: string
    /** Integration key of a PagerDuty Events API v2 integration. Required when type=pagerduty. */
    pagerduty_routing_key?: string
    /** Severity PagerDuty records on the incident. Used when type=pagerduty.
     *
     * * `critical` - critical
     * * `error` - error
     * * `warning` - warning
     * * `info` - info */
    pagerduty_severity?: PagerDutySeverityEnumApi
    /** PagerDuty service region of the account. Used when type=pagerduty.
     *
     * * `us` - us
     * * `eu` - eu */
    pagerduty_region?: PagerDutyRegionEnumApi
    /**
     * The alert transitions to send about. Defaults to every kind, or to firing and resolved for PagerDuty, which then hears each incident's trigger and resolve.
     * @minItems 1
     */
    event_kinds?: PlatformAlertDestinationEventKindEnumApi[]
}

export interface PlatformAlertDeleteDestinationApi {
    /**
     * IDs of the destinations to delete, as the list endpoint returns them.
     * @minItems 1
     * @maxItems 100
     */
    destination_ids: string[]
}

/**
 * The condition the check was evaluated against, as it was then, so its value reads in that condition's unit. Empty for a change.
 */
export type PlatformAlertEventApiCondition = { [key: string]: unknown }

/**
 * * `check` - Check
 * * `enable` - Enable
 * * `disable` - Disable
 * * `snooze` - Snooze
 * * `unsnooze` - Unsnooze
 * * `reset` - Reset
 * * `config_change` - Config change
 * * `handback` - Handback
 */
export type PlatformAlertEventKindEnumApi =
    (typeof PlatformAlertEventKindEnumApi)[keyof typeof PlatformAlertEventKindEnumApi]

export const PlatformAlertEventKindEnumApi = {
    Check: 'check',
    Enable: 'enable',
    Disable: 'disable',
    Snooze: 'snooze',
    Unsnooze: 'unsnooze',
    Reset: 'reset',
    ConfigChange: 'config_change',
    Handback: 'handback',
} as const

export interface PlatformAlertEventApi {
    /** When it happened. */
    occurred_at: string
    /** check for a check that moved the alert's state or failed, handback for a logs alert an operator handed back to the logs stack, else the change a person made.
     *
     * * `check` - Check
     * * `enable` - Enable
     * * `disable` - Disable
     * * `snooze` - Snooze
     * * `unsnooze` - Unsnooze
     * * `reset` - Reset
     * * `config_change` - Config change
     * * `handback` - Handback */
    kind: PlatformAlertEventKindEnumApi
    /** The alert's state before it.
     *
     * * `not_firing` - Not firing
     * * `firing` - Firing
     * * `no_data` - No data
     * * `errored` - Errored
     * * `snoozed` - Snoozed
     * * `broken` - Broken */
    previous_state: PlatformAlertStateEnumApi
    /** The alert's state after it.
     *
     * * `not_firing` - Not firing
     * * `firing` - Firing
     * * `no_data` - No data
     * * `errored` - Errored
     * * `snoozed` - Snoozed
     * * `broken` - Broken */
    state: PlatformAlertStateEnumApi
    /**
     * What a check measured. Null for a change, or a check that measured nothing.
     * @nullable
     */
    value: number | null
    /**
     * Why a check failed. Null otherwise.
     * @nullable
     */
    error_message: string | null
    /** Key of the group a check moved, as the grouping_key of the alert's instances. Empty for a change, or for an alert that does not group. */
    grouping_key: string
    /** The condition the check was evaluated against, as it was then, so its value reads in that condition's unit. Empty for a change. */
    condition: PlatformAlertEventApiCondition
}

export interface PlatformAlertSnoozeApi {
    /**
     * Time until which every group's notifications are muted. Must be in the future and at most 30 days away. Null clears the snooze. The alert keeps being checked.
     * @nullable
     */
    snooze_until: string | null
}

export interface PlatformAlertGroupSnoozeApi {
    /**
     * Key of the group to snooze, as the grouping_key of one of the alert's instances.
     * @maxLength 255
     */
    grouping_key: string
    /**
     * Time until which this group's notifications are muted. Must be in the future and at most 30 days away. Null clears the group's snooze. The group keeps being checked, and its firing stays open.
     * @nullable
     */
    snooze_until: string | null
}

export interface PlatformAlertSourceKindFacetValueApi {
    /** The source kind, as `source_kind` takes it.
     *
     * * `logs` - Logs
     * * `insight` - Insight
     * * `warehouse_source` - Warehouse source
     * * `warehouse_destination` - Warehouse destination
     * * `metrics` - Metrics
     * * `traces` - Traces
     * * `error_tracking` - Error tracking */
    value: PlatformAlertConfigurationSourceKindEnumApi
    /** How many alerts are of this source kind. */
    count: number
}

export interface PlatformAlertFacetsApi {
    /** Each source kind with at least one alert. */
    source_kinds: PlatformAlertSourceKindFacetValueApi[]
}

export type PlatformAlertsListParams = {
    /**
     * Only alerts created by the user with this UUID.
     */
    created_by?: string
    /**
     * Only the alert copied from, or created with, this source configuration, such as a logs alert's id.
     */
    legacy_configuration_id?: string
    /**
     * Number of results to return per page.
     * @maximum 1000
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Only alerts of this source kind, such as metrics. A kind the caller cannot read returns no alerts.
     *
     * * `logs` - Logs
     * * `insight` - Insight
     * * `warehouse_source` - Warehouse source
     * * `warehouse_destination` - Warehouse destination
     * * `metrics` - Metrics
     * * `traces` - Traces
     * * `error_tracking` - Error tracking
     * @minLength 1
     */
    source_kind?: PlatformAlertsListSourceKind
}

export type PlatformAlertsListSourceKind =
    (typeof PlatformAlertsListSourceKind)[keyof typeof PlatformAlertsListSourceKind]

export const PlatformAlertsListSourceKind = {
    Logs: 'logs',
    Insight: 'insight',
    WarehouseSource: 'warehouse_source',
    WarehouseDestination: 'warehouse_destination',
    Metrics: 'metrics',
    Traces: 'traces',
    ErrorTracking: 'error_tracking',
} as const

export type PlatformAlertsEventsListParams = {
    /**
     * Most events to return, newest first. Up to 100.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
}
