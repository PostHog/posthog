/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
export interface ExcerptChoiceRequestApi {
    /**
     * The finding the code excerpts should show.
     * @maxLength 6000
     */
    finding: string
    /**
     * Candidate code excerpts, best scored first.
     * @minItems 2
     * @maxItems 5
     * @items.maxLength 2000
     */
    excerpts: string[]
}

export interface ExcerptChoiceApi {
    /**
     * The excerpt that shows what the finding describes, or null when unsure.
     * @nullable
     */
    index: number | null
}

/**
 * * `computing` - Computing
 * * `ready` - Ready
 * * `failed` - Failed
 */
export type HighlightsStatusEnumApi = (typeof HighlightsStatusEnumApi)[keyof typeof HighlightsStatusEnumApi]

export const HighlightsStatusEnumApi = {
    Computing: 'computing',
    Ready: 'ready',
    Failed: 'failed',
} as const

/**
 * * `events` - Events
 * * `people` - People
 * * `number` - Number
 */
export type HighlightUnitEnumApi = (typeof HighlightUnitEnumApi)[keyof typeof HighlightUnitEnumApi]

export const HighlightUnitEnumApi = {
    Events: 'events',
    People: 'people',
    Number: 'number',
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

export interface HighlightValueFormatApi {
    /**
     * Number format of the insight, for example numeric, percentage or currency.
     * @nullable
     */
    format: string | null
    /**
     * Text the insight shows before each value.
     * @nullable
     */
    prefix: string | null
    /**
     * Text the insight shows after each value.
     * @nullable
     */
    postfix: string | null
    /**
     * Most decimal places the insight shows.
     * @nullable
     */
    decimal_places: number | null
}

/**
 * * `routine` - You open this often
 * * `dashboard` - On a dashboard you open often
 * * `key_metric` - Project key metric
 * * `popular` - Opened often in this project
 * * `watched` - You get updates on this
 * * `built` - You created or edited this
 * * `experiment` - An experiment you run
 * * `agent` - Your agents query this
 * * `evaluation` - An evaluation you created
 */
export type HighlightMetricReasonEnumApi =
    (typeof HighlightMetricReasonEnumApi)[keyof typeof HighlightMetricReasonEnumApi]

export const HighlightMetricReasonEnumApi = {
    Routine: 'routine',
    Dashboard: 'dashboard',
    KeyMetric: 'key_metric',
    Popular: 'popular',
    Watched: 'watched',
    Built: 'built',
    Experiment: 'experiment',
    Agent: 'agent',
    Evaluation: 'evaluation',
} as const

export interface HighlightMoverApi {
    /** Name of one series of the insight, for example a breakdown value. */
    label: string
    /** Value of the series for the last complete period. */
    value: number
    /**
     * Change of the series against the period before, in percent. Null when the period before is 0.
     * @nullable
     */
    change_pct: number | null
}

export interface HighlightExperimentResultApi {
    /** Name of the primary metric of the experiment. */
    metric_name: string
    /** Key of the variant the number compares with the control. */
    variant: string
    /** Key of the control variant. */
    control: string
    /** How many variants the experiment tests against the control. */
    variants: number
    /** Whether the difference of `variant` is significant. */
    significant: boolean
    /** Whether `variant` moves the metric toward its goal: up, or down for a metric that should decrease. */
    favorable: boolean
    /** How many people the result counts across every variant, or groups for an experiment on groups. */
    exposures: number
}

export interface HighlightMetricApi {
    /** Stable key of the metric: a key metric setting such as signup_event, insight:<short_id>, or experiment:<id>. */
    key: string
    /** Name of the key metric or of the insight, for example Sign-ups. */
    name: string
    /** Value for the last complete period: the last 7 complete days, or the last complete week or month. */
    value: number
    /** `events` for a count of events, `people` for unique people, `number` for an insight value.
     *
     * * `events` - Events
     * * `people` - People
     * * `number` - Number */
    unit: HighlightUnitEnumApi
    /**
     * Change against the period before, in percent. Null when the period before is 0.
     * @nullable
     */
    change_pct: number | null
    /** Values oldest first: daily for the last 28 complete days, or one value per week or month. */
    series: number[]
    /** What one value in `series` covers: a day, a week or a month.
     *
     * * `day` - Day
     * * `week` - Week
     * * `month` - Month */
    interval: CalendarUnitEnumApi
    /**
     * Path of the insight the metric comes from. For a key metric, a new trends insight of the same days.
     * @nullable
     */
    url: string | null
    /** How the insight formats its values. Null for a key metric and for an insight with plain numbers. */
    value_format: HighlightValueFormatApi | null
    /** The first day of the period each value in `series` covers, in the project's timezone. Same length and order as `series`. */
    period_starts: string[]
    /** Why the pulse suggests the metric: `routine` for an insight the person opens often, `dashboard` for a tile of a dashboard they open often, `key_metric` for a key metric of the project, shown only when the person has no numbers of their own, `popular` for an insight that many people in the project open, shown only when no other number would show, `watched` for an insight the person gets an alert or a subscription for, `built` for an insight the person created or edited recently, `experiment` for a running experiment the person created, `agent` for an insight the person's AI agents read on several days, `evaluation` for the pass rate of an evaluation the person created. Null for metrics computed before this field existed.
     *
     * * `routine` - You open this often
     * * `dashboard` - On a dashboard you open often
     * * `key_metric` - Project key metric
     * * `popular` - Opened often in this project
     * * `watched` - You get updates on this
     * * `built` - You created or edited this
     * * `experiment` - An experiment you run
     * * `agent` - Your agents query this
     * * `evaluation` - An evaluation you created */
    reason: HighlightMetricReasonEnumApi | null
    /**
     * Name of the dashboard the tile comes from when `reason` is `dashboard`, else null.
     * @nullable
     */
    dashboard_name: string | null
    /**
     * Id of the dashboard the tile comes from, with its filters applied. Pass it when pinning the tile. Null otherwise.
     * @nullable
     */
    dashboard_id: number | null
    /**
     * On how many of the last 14 days the person opened the insight, or the dashboard of the tile. Null for a key metric.
     * @nullable
     */
    opened_days: number | null
    /**
     * The last day the person opened the insight, or the dashboard of the tile, in the project's timezone. Null for a key metric.
     * @nullable
     */
    last_opened: string | null
    /**
     * Value for the period before the last complete one, the base of `change_pct`. Null when unknown.
     * @nullable
     */
    previous_value: number | null
    /** For an insight with several series, the series that changed most last period, biggest change first. Empty otherwise. */
    movers: HighlightMoverApi[]
    /** The primary metric result of an experiment. Then `value` is the change of `variant` against the control, in percent, and `series` is empty. Null for other metrics. */
    experiment: HighlightExperimentResultApi | null
}

/**
 * * `pending` - Loading
 * * `ready` - Ready
 * * `empty` - No data
 * * `error` - Could not load
 */
export type PulseSlotStatusEnumApi = (typeof PulseSlotStatusEnumApi)[keyof typeof PulseSlotStatusEnumApi]

export const PulseSlotStatusEnumApi = {
    Pending: 'pending',
    Ready: 'ready',
    Empty: 'empty',
    Error: 'error',
} as const

export interface PulseSlotApi {
    /** Why this number is selected, when known before its value arrives.
     *
     * * `routine` - You open this often
     * * `dashboard` - On a dashboard you open often
     * * `key_metric` - Project key metric
     * * `popular` - Opened often in this project
     * * `watched` - You get updates on this
     * * `built` - You created or edited this
     * * `experiment` - An experiment you run
     * * `agent` - Your agents query this
     * * `evaluation` - An evaluation you created */
    reason?: HighlightMetricReasonEnumApi | null
    /** Stable key of the selected number. */
    key: string
    /** Title available before the number is computed. */
    name: string
    /** Loading state of this number.
     *
     * * `pending` - Loading
     * * `ready` - Ready
     * * `empty` - No data
     * * `error` - Could not load */
    status: PulseSlotStatusEnumApi
    /**
     * Path to the source, relative to the project.
     * @nullable
     */
    url: string | null
    /** Measurement interval, when known.
     *
     * * `day` - Day
     * * `week` - Week
     * * `month` - Month */
    interval: CalendarUnitEnumApi | null
}

/**
 * * `risk` - Risk
 * * `opportunity` - Opportunity
 */
export type HighlightLabelEnumApi = (typeof HighlightLabelEnumApi)[keyof typeof HighlightLabelEnumApi]

export const HighlightLabelEnumApi = {
    Risk: 'risk',
    Opportunity: 'opportunity',
} as const

/**
 * * `P1` - P1
 * * `P2` - P2
 * * `P3` - P3
 * * `P4` - P4
 */
export type HighlightPriorityEnumApi = (typeof HighlightPriorityEnumApi)[keyof typeof HighlightPriorityEnumApi]

export const HighlightPriorityEnumApi = {
    P1: 'P1',
    P2: 'P2',
    P3: 'P3',
    P4: 'P4',
} as const

export interface HighlightItemApi {
    /** Stable key of the item for this person and day. */
    key: string
    /** `risk` when something got worse or broke, `opportunity` when the person can act to gain.
     *
     * * `risk` - Risk
     * * `opportunity` - Opportunity */
    label: HighlightLabelEnumApi
    /** Priority on the same scale as report priorities. `P1` for a risk with a score of 0.75 or more, `P2` for another risk, `P3` for an opportunity with a score of 0.4 or more, `P4` for another opportunity.
     *
     * * `P1` - P1
     * * `P2` - P2
     * * `P3` - P3
     * * `P4` - P4 */
    priority: HighlightPriorityEnumApi
    /** One sentence that says what happened, with numbers. */
    title: string
    /** One or two short sentences with the comparison and the next action. */
    detail: string
    /**
     * Path in the app to open, relative to the project.
     * @nullable
     */
    url: string | null
    /**
     * Values behind the item for a small trend line, oldest first. Null when the item has no trend.
     * @nullable
     */
    series: number[] | null
    /** Importance weighted by relevance, from 0 to 1. */
    score: number
    /** Name of the highlight source that found the item, for example alerts. */
    source: string
    /**
     * Product that declares the source, for example feature_flags. Null for items stored before this field existed and for sources that no product declares any more.
     * @nullable
     */
    product?: string | null
}

/**
 * * `ready` - Ready
 * * `unavailable` - Unavailable
 */
export type HighlightPinStatusEnumApi = (typeof HighlightPinStatusEnumApi)[keyof typeof HighlightPinStatusEnumApi]

export const HighlightPinStatusEnumApi = {
    Ready: 'ready',
    Unavailable: 'unavailable',
} as const

export interface HighlightPinApi {
    /** Key of a number the person keeps on their home. */
    key: string
    /** `ready` when the number is in `pulse`. `unavailable` when it has no number to show, for example a deleted insight, one that is not a trend, or a query that failed or did not finish in time. A pin missing from this list was added after these highlights were computed.
     *
     * * `ready` - Ready
     * * `unavailable` - Unavailable */
    status: HighlightPinStatusEnumApi
}

export interface HighlightsApi {
    /** `ready` when the content is fresh. `computing` while new highlights are being computed: the content includes available results and, when enabled, pending number details. Otherwise it is the last ready highlights of the day, or empty. Poll again every 2 seconds until the status changes. `failed` when the last computation failed: the content is the last ready highlights of the day, or empty.
     *
     * * `computing` - Computing
     * * `ready` - Ready
     * * `failed` - Failed */
    status: HighlightsStatusEnumApi
    /**
     * When the content was computed. Null when no highlights were computed yet today.
     * @nullable
     */
    generated_at: string | null
    /** The day the highlights are for, in the project's timezone. */
    day: string
    /** Midnight at the end of `day` in the project's timezone, when the next day's highlights start. Load them again then. */
    refresh_at: string
    /** Key metrics of the project from its settings. */
    pulse: HighlightMetricApi[]
    /**
     * Selected numbers in stable display order, including unfinished numbers. Ready values are in pulse. Null only in results stored before every computation listed its numbers.
     * @nullable
     */
    pulse_slots?: PulseSlotApi[] | null
    /** Up to 6 items, the highest scores across sources, in display order: by `priority`, then by `score`, highest first. */
    items: HighlightItemApi[]
    /** The numbers the person keeps, in their order, with the state of each one. Pinned numbers lead `pulse`. */
    pins: HighlightPinApi[]
}

/**
 * * `link` - Link
 * * `section` - Section
 */
export type PlaceItemKindEnumApi = (typeof PlaceItemKindEnumApi)[keyof typeof PlaceItemKindEnumApi]

export const PlaceItemKindEnumApi = {
    Link: 'link',
    Section: 'section',
} as const

export interface PlaceItemApi {
    /** Id of the item, unique inside its place. */
    id: string
    /** link: a row that opens a page. section: a heading that groups the links after it, up to the next section.
     *
     * * `link` - Link
     * * `section` - Section */
    kind: PlaceItemKindEnumApi
    /**
     * Name of the page or the section.
     * @maxLength 200
     */
    label: string
    /**
     * Path of the page inside PostHog, starting with /, such as /insights or /dashboard/12. Leave out the /project/<id> prefix. Links to other sites are rejected.
     * @maxLength 2000
     * @nullable
     */
    href?: string | null
    /**
     * Record type when the link opens one record, such as insight, dashboard or feature_flag. Empty for a product page.
     * @maxLength 100
     * @nullable
     */
    type?: string | null
    /**
     * Product icon the link shows. Set by the app.
     * @maxLength 100
     * @nullable
     */
    icon_type?: string | null
    /**
     * Colors of the product icon. Set by the app.
     * @maxItems 2
     * @nullable
     * @items.maxLength 200
     */
    icon_color?: string[] | null
    /**
     * Name the person gave the link in this place. Shown in place of label when set.
     * @maxLength 200
     * @nullable
     */
    name?: string | null
    /**
     * Icon key. Leave out to show the icon of the product the link points to.
     * @maxLength 40
     * @nullable
     */
    icon?: string | null
}

export interface PlaceLinkTargetApi {
    /**
     * Path of the page inside PostHog, starting with /, such as /insights or /dashboard/12. Leave out the /project/<id> prefix. Links to other sites are rejected.
     * @maxLength 2000
     */
    href: string
    /**
     * Name of the page.
     * @maxLength 200
     */
    label: string
    /**
     * Record type, if any.
     * @maxLength 100
     * @nullable
     */
    type?: string | null
    /**
     * Product icon the tile shows. Set by the app.
     * @maxLength 100
     * @nullable
     */
    icon_type?: string | null
    /**
     * Colors of the product icon. Set by the app.
     * @maxItems 2
     * @nullable
     * @items.maxLength 200
     */
    icon_color?: string[] | null
}

export interface PlaceApi {
    /** Id of the place. */
    id: string
    /**
     * Name under the place's tile on the rail.
     * @maxLength 200
     */
    name: string
    /**
     * Icon key of the tile. Empty on a link tile shows the page's icon.
     * @maxLength 40
     */
    icon: string
    /** Links and section headings in the place's sidebar, in order. Empty for a link tile. */
    items: PlaceItemApi[]
    /** Whether the sidebar shows the person's pinned pages. */
    show_pinned: boolean
    /** Whether the sidebar shows the pages the person opened recently. */
    show_recents: boolean
    /** Whether Pinned and Recents list pages from every product, not only the products in this place. */
    all_products: boolean
    /**
     * Key of the default place this one started from, if any.
     * @nullable
     */
    builtin?: string | null
    /**
     * Page the place opens when it is a default place.
     * @nullable
     */
    home_href?: string | null
    /** Set for a link tile: the tile opens this page with no sidebar. */
    link?: PlaceLinkTargetApi | null
}

/**
 * * `icons-labels` - Icons and labels
 * * `icons` - Icons only
 */
export type RailDisplayEnumApi = (typeof RailDisplayEnumApi)[keyof typeof RailDisplayEnumApi]

export const RailDisplayEnumApi = {
    IconsLabels: 'icons-labels',
    Icons: 'icons',
} as const

export interface PlacesApi {
    /**
     * The person's rail, top to bottom. Null until the person opens the new navigation once, which saves the default places.
     * @nullable
     */
    places: PlaceApi[] | null
    /** Whether the rail shows icons with labels or icons only.
     *
     * * `icons-labels` - Icons and labels
     * * `icons` - Icons only */
    rail_display: RailDisplayEnumApi
    /** Version of the stored places. Every change adds 1. */
    version: number
}

export interface ReplacePlacesApi {
    /**
     * The whole rail, top to bottom. Null resets to defaults.
     * @nullable
     */
    places: PlaceApi[] | null
    /** Whether the rail shows icons with labels or icons only.
     *
     * * `icons-labels` - Icons and labels
     * * `icons` - Icons only */
    rail_display: RailDisplayEnumApi
    /**
     * The version the change starts from. The call fails with 409 and the current places when another change came first.
     * @minimum 0
     */
    base_version: number
}

/**
 * * `home` - Home
 * * `chats` - Chats
 * * `analytics` - Analytics
 * * `people` - People
 * * `release` - Release
 * * `monitor` - Monitor
 * * `automate` - Automate
 * * `data` - Data
 * * `star` - Star
 * * `bolt` - Bolt
 * * `bug` - Bug
 * * `flask` - Flask
 * * `rocket` - Rocket
 * * `heart` - Heart
 * * `target` - Target
 * * `book` - Book
 * * `globe` - Globe
 * * `letter` - Letter
 * * `sparkles` - Sparkles
 * * `folder` - Folder
 * * `bell` - Bell
 * * `code` - Code
 * * `shield` - Shield
 * * `stack` - Stack
 * * `dashboard` - Dashboard
 * * `list` - List
 * * `graph` - Graph
 * * `pulse` - Pulse
 * * `bulb` - Light bulb
 * * `calendar` - Calendar
 * * `cake` - Cake
 * * `megaphone` - Megaphone
 * * `wrench` - Wrench
 * * `testtube` - Test tube
 * * `notebook` - Notebook
 * * `piggy` - Piggy bank
 * * `coffee` - Coffee
 * * `puzzle` - Puzzle
 * * `lock` - Lock
 * * `headset` - Headset
 */
export type PlaceIconEnumApi = (typeof PlaceIconEnumApi)[keyof typeof PlaceIconEnumApi]

export const PlaceIconEnumApi = {
    Home: 'home',
    Chats: 'chats',
    Analytics: 'analytics',
    People: 'people',
    Release: 'release',
    Monitor: 'monitor',
    Automate: 'automate',
    Data: 'data',
    Star: 'star',
    Bolt: 'bolt',
    Bug: 'bug',
    Flask: 'flask',
    Rocket: 'rocket',
    Heart: 'heart',
    Target: 'target',
    Book: 'book',
    Globe: 'globe',
    Letter: 'letter',
    Sparkles: 'sparkles',
    Folder: 'folder',
    Bell: 'bell',
    Code: 'code',
    Shield: 'shield',
    Stack: 'stack',
    Dashboard: 'dashboard',
    List: 'list',
    Graph: 'graph',
    Pulse: 'pulse',
    Bulb: 'bulb',
    Calendar: 'calendar',
    Cake: 'cake',
    Megaphone: 'megaphone',
    Wrench: 'wrench',
    Testtube: 'testtube',
    Notebook: 'notebook',
    Piggy: 'piggy',
    Coffee: 'coffee',
    Puzzle: 'puzzle',
    Lock: 'lock',
    Headset: 'headset',
} as const

export interface PatchedUpdatePlaceApi {
    /**
     * New name under the tile.
     * @maxLength 120
     */
    name?: string
    /** New icon of the tile.
     *
     * * `home` - Home
     * * `chats` - Chats
     * * `analytics` - Analytics
     * * `people` - People
     * * `release` - Release
     * * `monitor` - Monitor
     * * `automate` - Automate
     * * `data` - Data
     * * `star` - Star
     * * `bolt` - Bolt
     * * `bug` - Bug
     * * `flask` - Flask
     * * `rocket` - Rocket
     * * `heart` - Heart
     * * `target` - Target
     * * `book` - Book
     * * `globe` - Globe
     * * `letter` - Letter
     * * `sparkles` - Sparkles
     * * `folder` - Folder
     * * `bell` - Bell
     * * `code` - Code
     * * `shield` - Shield
     * * `stack` - Stack
     * * `dashboard` - Dashboard
     * * `list` - List
     * * `graph` - Graph
     * * `pulse` - Pulse
     * * `bulb` - Light bulb
     * * `calendar` - Calendar
     * * `cake` - Cake
     * * `megaphone` - Megaphone
     * * `wrench` - Wrench
     * * `testtube` - Test tube
     * * `notebook` - Notebook
     * * `piggy` - Piggy bank
     * * `coffee` - Coffee
     * * `puzzle` - Puzzle
     * * `lock` - Lock
     * * `headset` - Headset */
    icon?: PlaceIconEnumApi
    /** Whether the sidebar shows pinned pages. */
    show_pinned?: boolean
    /** Whether the sidebar shows recent pages. */
    show_recents?: boolean
    /** Whether Pinned and Recents list pages from every product. */
    all_products?: boolean
    /**
     * New index on the rail, 0 for the top.
     * @minimum 0
     * @nullable
     */
    position?: number | null
}

export interface SetPlaceIconApi {
    /**
     * Id of a link inside the place. Leave out to change the icon of the place's tile on the rail.
     * @maxLength 64
     * @nullable
     */
    item_id?: string | null
    /** Icon key from the icon list. Leave out to reset: a link or link tile shows its page's own icon, and a place shows the star.
     *
     * * `home` - Home
     * * `chats` - Chats
     * * `analytics` - Analytics
     * * `people` - People
     * * `release` - Release
     * * `monitor` - Monitor
     * * `automate` - Automate
     * * `data` - Data
     * * `star` - Star
     * * `bolt` - Bolt
     * * `bug` - Bug
     * * `flask` - Flask
     * * `rocket` - Rocket
     * * `heart` - Heart
     * * `target` - Target
     * * `book` - Book
     * * `globe` - Globe
     * * `letter` - Letter
     * * `sparkles` - Sparkles
     * * `folder` - Folder
     * * `bell` - Bell
     * * `code` - Code
     * * `shield` - Shield
     * * `stack` - Stack
     * * `dashboard` - Dashboard
     * * `list` - List
     * * `graph` - Graph
     * * `pulse` - Pulse
     * * `bulb` - Light bulb
     * * `calendar` - Calendar
     * * `cake` - Cake
     * * `megaphone` - Megaphone
     * * `wrench` - Wrench
     * * `testtube` - Test tube
     * * `notebook` - Notebook
     * * `piggy` - Piggy bank
     * * `coffee` - Coffee
     * * `puzzle` - Puzzle
     * * `lock` - Lock
     * * `headset` - Headset */
    icon?: PlaceIconEnumApi | null
}

export interface PlaceItemDraftApi {
    /** link: a row that opens a page. section: a heading that groups the links after it.
     *
     * * `link` - Link
     * * `section` - Section */
    kind: PlaceItemKindEnumApi
    /**
     * Name of the page or the section.
     * @maxLength 120
     */
    label: string
    /**
     * Required for a link. Path of the page inside PostHog, starting with /, such as /insights or /dashboard/12. Leave out the /project/<id> prefix. Links to other sites are rejected.
     * @maxLength 2000
     * @nullable
     */
    href?: string | null
    /**
     * Record type when the link opens one record, such as insight, dashboard, feature_flag or cohort. Leave out for a product page.
     * @maxLength 100
     * @nullable
     */
    type?: string | null
    /** Icon key. Leave out to show the icon of the product the link points to.
     *
     * * `home` - Home
     * * `chats` - Chats
     * * `analytics` - Analytics
     * * `people` - People
     * * `release` - Release
     * * `monitor` - Monitor
     * * `automate` - Automate
     * * `data` - Data
     * * `star` - Star
     * * `bolt` - Bolt
     * * `bug` - Bug
     * * `flask` - Flask
     * * `rocket` - Rocket
     * * `heart` - Heart
     * * `target` - Target
     * * `book` - Book
     * * `globe` - Globe
     * * `letter` - Letter
     * * `sparkles` - Sparkles
     * * `folder` - Folder
     * * `bell` - Bell
     * * `code` - Code
     * * `shield` - Shield
     * * `stack` - Stack
     * * `dashboard` - Dashboard
     * * `list` - List
     * * `graph` - Graph
     * * `pulse` - Pulse
     * * `bulb` - Light bulb
     * * `calendar` - Calendar
     * * `cake` - Cake
     * * `megaphone` - Megaphone
     * * `wrench` - Wrench
     * * `testtube` - Test tube
     * * `notebook` - Notebook
     * * `piggy` - Piggy bank
     * * `coffee` - Coffee
     * * `puzzle` - Puzzle
     * * `lock` - Lock
     * * `headset` - Headset */
    icon?: PlaceIconEnumApi | null
}

export interface AddPlaceItemsApi {
    /** Links and section headings to add, in order. A section groups the links after it. */
    items: PlaceItemDraftApi[]
    /**
     * Index in the place's item list where the new items go. Leave out to add them last.
     * @minimum 0
     * @nullable
     */
    position?: number | null
}

export interface PatchedUpdatePlaceItemApi {
    /**
     * New name. For a link, the name shown in this place; for a section, its heading.
     * @maxLength 120
     */
    label?: string
    /** New icon of a link. Null shows the page's own icon.
     *
     * * `home` - Home
     * * `chats` - Chats
     * * `analytics` - Analytics
     * * `people` - People
     * * `release` - Release
     * * `monitor` - Monitor
     * * `automate` - Automate
     * * `data` - Data
     * * `star` - Star
     * * `bolt` - Bolt
     * * `bug` - Bug
     * * `flask` - Flask
     * * `rocket` - Rocket
     * * `heart` - Heart
     * * `target` - Target
     * * `book` - Book
     * * `globe` - Globe
     * * `letter` - Letter
     * * `sparkles` - Sparkles
     * * `folder` - Folder
     * * `bell` - Bell
     * * `code` - Code
     * * `shield` - Shield
     * * `stack` - Stack
     * * `dashboard` - Dashboard
     * * `list` - List
     * * `graph` - Graph
     * * `pulse` - Pulse
     * * `bulb` - Light bulb
     * * `calendar` - Calendar
     * * `cake` - Cake
     * * `megaphone` - Megaphone
     * * `wrench` - Wrench
     * * `testtube` - Test tube
     * * `notebook` - Notebook
     * * `piggy` - Piggy bank
     * * `coffee` - Coffee
     * * `puzzle` - Puzzle
     * * `lock` - Lock
     * * `headset` - Headset */
    icon?: PlaceIconEnumApi | null
}

export interface MovePlaceItemApi {
    /**
     * Id of the place to move the item to. Leave out to reorder it inside its place.
     * @nullable
     */
    to_place_id?: string | null
    /**
     * Index in the target place's item list. Leave out to put it last.
     * @minimum 0
     * @nullable
     */
    position?: number | null
    /** Keep the item in its place and add a copy to the target. */
    copy?: boolean
}

export interface CreatePlaceApi {
    /**
     * Name under the tile on the rail.
     * @maxLength 120
     */
    name: string
    /** Icon of the tile. Defaults to star, or to the page's icon for a link tile.
     *
     * * `home` - Home
     * * `chats` - Chats
     * * `analytics` - Analytics
     * * `people` - People
     * * `release` - Release
     * * `monitor` - Monitor
     * * `automate` - Automate
     * * `data` - Data
     * * `star` - Star
     * * `bolt` - Bolt
     * * `bug` - Bug
     * * `flask` - Flask
     * * `rocket` - Rocket
     * * `heart` - Heart
     * * `target` - Target
     * * `book` - Book
     * * `globe` - Globe
     * * `letter` - Letter
     * * `sparkles` - Sparkles
     * * `folder` - Folder
     * * `bell` - Bell
     * * `code` - Code
     * * `shield` - Shield
     * * `stack` - Stack
     * * `dashboard` - Dashboard
     * * `list` - List
     * * `graph` - Graph
     * * `pulse` - Pulse
     * * `bulb` - Light bulb
     * * `calendar` - Calendar
     * * `cake` - Cake
     * * `megaphone` - Megaphone
     * * `wrench` - Wrench
     * * `testtube` - Test tube
     * * `notebook` - Notebook
     * * `piggy` - Piggy bank
     * * `coffee` - Coffee
     * * `puzzle` - Puzzle
     * * `lock` - Lock
     * * `headset` - Headset */
    icon?: PlaceIconEnumApi | null
    /** Links and section headings to fill the place with, in order. A section groups the links after it. */
    items?: PlaceItemDraftApi[]
    /** Makes a link tile instead of a place: the tile opens this page with no sidebar, and items are ignored. */
    link?: PlaceLinkTargetApi | null
    /**
     * Index on the rail, 0 for the top. Leave out to add it last.
     * @minimum 0
     * @nullable
     */
    position?: number | null
    /** Whether the sidebar shows pinned pages. */
    show_pinned?: boolean
    /** Whether the sidebar shows recent pages. */
    show_recents?: boolean
    /** Whether Pinned and Recents list pages from every product. */
    all_products?: boolean
}

export interface RailDisplayApi {
    /** icons-labels shows names under the icons. icons shows icons only, in a narrower rail.
     *
     * * `icons-labels` - Icons and labels
     * * `icons` - Icons only */
    rail_display: RailDisplayEnumApi
}

export interface PlaceIconOptionApi {
    /** Icon key to pass to the icon tool. */
    key: string
    /** What the icon shows, for example Rocket. */
    label: string
}

export interface PlaceIconsApi {
    /** Every icon a place or a link can show. */
    icons: PlaceIconOptionApi[]
}

export interface PulsePinApi {
    /**
     * Key of the number to keep: a key metric setting such as signup_event, or insight:<short_id>.
     * @maxLength 200
     */
    key: string
    /**
     * Name to show for the number until the highlights compute its value.
     * @maxLength 400
     */
    name: string
    /**
     * For an insight pinned from a dashboard tile, the dashboard whose filters it keeps. Null otherwise.
     * @nullable
     */
    dashboard_id?: number | null
}

export interface HiddenPulseNumberApi {
    /** Key of the hidden number: a key metric setting such as signup_event, or insight:<short_id>. */
    key: string
    /** Current name of the number. */
    name: string
}

export interface PulsePinsApi {
    /** Numbers the person keeps at the start of the key numbers, in order. Suggestions fill the free places. Only the first 4 distinct keys are kept. At most 20 entries. */
    pins: PulsePinApi[]
    /** Numbers the person hid from the key numbers, oldest first. Suggestions skip them. Change them with the hidden numbers endpoint. */
    readonly hidden: readonly HiddenPulseNumberApi[]
}

export interface SetHiddenPulseNumbersApi {
    /**
     * Keys of every number to hide, oldest first. Replaces the hidden numbers. At most 50 keys.
     * @maxItems 50
     * @items.maxLength 200
     */
    keys: string[]
}

export interface HiddenPulseNumbersApi {
    /** Numbers the person hid from the key numbers, oldest first. Numbers the person can no longer see are left out. */
    hidden: HiddenPulseNumberApi[]
}

/**
 * * `lead` - Lead
 * * `impact` - Impact
 */
export type FigureTextEnumApi = (typeof FigureTextEnumApi)[keyof typeof FigureTextEnumApi]

export const FigureTextEnumApi = {
    Lead: 'lead',
    Impact: 'impact',
} as const

/**
 * * `signal` - Signal
 * * `research` - Agent's research
 */
export type FigureSourceKindEnumApi = (typeof FigureSourceKindEnumApi)[keyof typeof FigureSourceKindEnumApi]

export const FigureSourceKindEnumApi = {
    Signal: 'signal',
    Research: 'research',
} as const

/**
 * * `code` - Code
 * * `slack` - Slack
 */
export type CitedSourceEnumApi = (typeof CitedSourceEnumApi)[keyof typeof CitedSourceEnumApi]

export const CitedSourceEnumApi = {
    Code: 'code',
    Slack: 'slack',
} as const

export interface RecordingTargetApi {
    /** The recording's session id. */
    session_id: string
    /**
     * Where the player starts, a few seconds before the finding.
     * @nullable
     */
    start_at: string | null
    /**
     * The finding's time in the recording, as MM:SS.
     * @nullable
     */
    offset: string | null
    /**
     * Where the player starts, in seconds from the recording start. Null without an offset.
     * @nullable
     */
    seek_seconds: number | null
}

export interface PageLinkApi {
    /** Where the link goes, outside PostHog. */
    url: string
    /** The link text. */
    text: string
}

export interface CodeFileApi {
    /** The repository as owner/name. */
    repo: string
    /** The file path in the repository. */
    path: string
}

export interface PreviewLineApi {
    /** One line of the preview block. */
    text: string
    /** Whether the line is secondary, such as a stack frame. */
    quiet: boolean
}

export interface SignalPreviewApi {
    /** What expanding the signal shows, such as 'Show the stack trace'. */
    hint: string
    /** Repository files to quote, the finding's own file first. */
    code: CodeFileApi[]
    /** A preformatted block, such as a stack trace or a query. */
    block: PreviewLineApi[]
    /** The finding's text beyond its first sentence. */
    text: string
    /** Short facts about the source. */
    facts: string[]
    /** A link that replaces the signal's own destination. */
    link: PageLinkApi | null
    /**
     * A label that replaces the label of the signal's own destination.
     * @nullable
     */
    link_label: string | null
}

/**
 * The emitter's extra fields as it sent them, used to link to the source object. Values are any JSON.
 */
export type SignalViewApiExtra = { [key: string]: unknown }

export interface SignalViewApi {
    /** The signal's id. */
    signal_id: string
    /** The product that emitted the signal. */
    source_product: string
    /** The kind of signal within its product. */
    source_type: string
    /** The id of the source object, such as an issue or a ticket. */
    source_id: string
    /** The signal's text as emitted. */
    content: string
    /** When the signal happened. */
    timestamp: string
    /** The emitter's extra fields as it sent them, used to link to the source object. Values are any JSON. */
    extra: SignalViewApiExtra
    /** The signal as one short line. */
    headline: string
    /** The signal's first sentence. */
    lead: string
    /** Identifiers such as a pull request or ticket number, joined by dots. */
    meta: string
    /** What a scout finding cites: code or a Slack thread.
     *
     * * `code` - Code
     * * `slack` - Slack */
    cited: CitedSourceEnumApi | null
    /** The recording the signal plays, if any. */
    recording: RecordingTargetApi | null
    /** Where a scout finding links outside PostHog, if anywhere. */
    link: PageLinkApi | null
    /** What expanding the signal shows, if anything. */
    preview: SignalPreviewApi | null
}

export interface FigureQuoteApi {
    /** Where the number comes from: a signal or the agent's research.
     *
     * * `signal` - Signal
     * * `research` - Agent's research */
    kind: FigureSourceKindEnumApi
    /** The signal that states the number. Null when the agent's research states it. */
    signal: SignalViewApi | null
    /** When the source was written. */
    at: string
    /** The source sentence that states the number. */
    sentence: string
    /** Where the number starts in the sentence. */
    start: number
    /** Where the number ends in the sentence. */
    end: number
}

export interface FigureMarkApi {
    /** The page text the number is in: the lead or the impact sentence.
     *
     * * `lead` - Lead
     * * `impact` - Impact */
    text: FigureTextEnumApi
    /** Where the number starts in that text, as the reader sees it. */
    start: number
    /** Where the number ends in that text. */
    end: number
    /** The number as the page shows it. */
    figure: string
    /** The sentence that states the same result. */
    quote: FigureQuoteApi
}

export interface FigureMarksApi {
    /** The numbers to mark, at most 4, each with its source. */
    marks: FigureMarkApi[]
}

/**
 * * `problem` - Problem
 * * `cause` - Cause
 * * `fix` - Fix
 */
export type KeyClauseRoleEnumApi = (typeof KeyClauseRoleEnumApi)[keyof typeof KeyClauseRoleEnumApi]

export const KeyClauseRoleEnumApi = {
    Problem: 'problem',
    Cause: 'cause',
    Fix: 'fix',
} as const

export interface KeyClauseApi {
    /** Where the clause starts in its text, as the reader sees it. */
    start: number
    /** Where the clause ends in its text. */
    end: number
    /** What the clause tells the reader.
     *
     * * `problem` - Problem
     * * `cause` - Cause
     * * `fix` - Fix */
    role: KeyClauseRoleEnumApi
    /** Sentences from the report that explain the clause further. */
    expansion: string[]
}

export interface ReportKeyClausesApi {
    /** The clauses that state the problem or its cause in the lead. */
    lead: KeyClauseApi[]
    /** The clauses that state the problem or its cause in the impact sentence. */
    impact: KeyClauseApi[]
    /** The clause that states the fix in the proposal. */
    proposal: KeyClauseApi[]
}

export interface PullRequestLinkApi {
    /** The pull request on GitHub. */
    url: string
    /** The pull request number. */
    number: number
}

/**
 * * `tickets` - Support tickets
 * * `query-hours` - Database hours
 */
export type ImpactNumberKeyEnumApi = (typeof ImpactNumberKeyEnumApi)[keyof typeof ImpactNumberKeyEnumApi]

export const ImpactNumberKeyEnumApi = {
    Tickets: 'tickets',
    QueryHours: 'query-hours',
} as const

export interface ImpactWorkingApi {
    /** How the number is worked out, such as '120 ms × 30,000 calls'. */
    expression: string
    /** What the working comes to, such as '1.00 hours a day'. */
    result: string
}

export interface ImpactNumberApi {
    /** Which number this is: distinct support tickets or database hours a day.
     *
     * * `tickets` - Support tickets
     * * `query-hours` - Database hours */
    key: ImpactNumberKeyEnumApi
    /** The number as shown, such as '2' or '1 hour'. */
    value: string
    /** The sentence that follows the number. */
    sentence: string
    /** The signal the number comes from, if one does. */
    signal: SignalViewApi | null
    /** The figures in the signal's headline to mark. */
    values: string[]
    /** How the number is worked out, if it is. */
    working: ImpactWorkingApi | null
}

export interface ReportPageApi {
    /** The summary's opening paragraph, as markdown. */
    lead: string
    /** The proposed fix cut to whole sentences, as markdown. Empty when the report proposes none. */
    proposal: string
    /** The impact section cut to whole sentences, as markdown, when it states a measurement. Empty otherwise. */
    impact_sentence: string
    /** The pull request the proposal names, or else the summary, when it names exactly one. */
    named_pull_request: PullRequestLinkApi | null
    /** Whether the proposal names any pull request. */
    solution_names_pull_request: boolean
    /** The signals to show as evidence, at most 3, newest first, one per source first. */
    evidence: SignalViewApi[]
    /** How many distinct source objects the report's newest 100 signals come from. The impact numbers and last seen use the same signals. */
    source_count: number
    /** Numbers the signals size the problem with, such as distinct support tickets. */
    impact_numbers: ImpactNumberApi[]
    /**
     * When the newest session, ticket or alert behind the report happened.
     * @nullable
     */
    last_seen: string | null
}

/**
 * * `beret` - Beret
 * * `cap` - Cap
 * * `chef` - Chef hat
 * * `cowboy` - Cowboy hat
 * * `eyepatch` - Eyepatch
 * * `flag` - Flag
 * * `glasses` - Glasses
 * * `graduation` - Graduation cap
 * * `parrot` - Parrot
 * * `party` - Party hat
 * * `pineapple` - Pineapple
 * * `sunglasses` - Sunglasses
 * * `tophat` - Top hat
 * * `xmas-antlers` - Christmas antlers
 * * `xmas-hat` - Christmas hat
 * * `xmas-scarf` - Christmas scarf
 */
export type HogAccessoryEnumApi = (typeof HogAccessoryEnumApi)[keyof typeof HogAccessoryEnumApi]

export const HogAccessoryEnumApi = {
    Beret: 'beret',
    Cap: 'cap',
    Chef: 'chef',
    Cowboy: 'cowboy',
    Eyepatch: 'eyepatch',
    Flag: 'flag',
    Glasses: 'glasses',
    Graduation: 'graduation',
    Parrot: 'parrot',
    Party: 'party',
    Pineapple: 'pineapple',
    Sunglasses: 'sunglasses',
    Tophat: 'tophat',
    XmasAntlers: 'xmas-antlers',
    XmasHat: 'xmas-hat',
    XmasScarf: 'xmas-scarf',
} as const

/**
 * * `bell` - Bell
 * * `bug` - Bug
 * * `check` - Check
 * * `flag` - Flag
 * * `graph` - Graph
 * * `laptop` - Laptop
 * * `message` - Message
 * * `notification` - Notification
 * * `plug` - Plug
 * * `pulse` - Pulse
 * * `rocket` - Rocket
 * * `server` - Server
 * * `sparkles` - Sparkles
 * * `toggle` - Toggle
 * * `warning` - Warning
 */
export type SeasonalItemIconEnumApi = (typeof SeasonalItemIconEnumApi)[keyof typeof SeasonalItemIconEnumApi]

export const SeasonalItemIconEnumApi = {
    Bell: 'bell',
    Bug: 'bug',
    Check: 'check',
    Flag: 'flag',
    Graph: 'graph',
    Laptop: 'laptop',
    Message: 'message',
    Notification: 'notification',
    Plug: 'plug',
    Pulse: 'pulse',
    Rocket: 'rocket',
    Server: 'server',
    Sparkles: 'sparkles',
    Toggle: 'toggle',
    Warning: 'warning',
} as const

/**
 * * `ask_ai` - Do it with PostHog AI
 * * `open_page` - Open a page in PostHog
 * * `open_url` - Open a PostHog guide in a new tab
 */
export type SeasonalActionKindEnumApi = (typeof SeasonalActionKindEnumApi)[keyof typeof SeasonalActionKindEnumApi]

export const SeasonalActionKindEnumApi = {
    AskAi: 'ask_ai',
    OpenPage: 'open_page',
    OpenUrl: 'open_url',
} as const

export interface SeasonalActionApi {
    /** What the item's button does. ask_ai starts PostHog AI with the prompt. open_page opens a page in PostHog. open_url opens a PostHog guide in a new tab.
     *
     * * `ask_ai` - Do it with PostHog AI
     * * `open_page` - Open a page in PostHog
     * * `open_url` - Open a PostHog guide in a new tab */
    kind: SeasonalActionKindEnumApi
    /**
     * For ask_ai, the prompt PostHog AI starts with. Null for other actions.
     * @nullable
     */
    prompt?: string | null
    /**
     * For open_page, the path inside the project to open, such as /error_tracking. Null for other actions.
     * @nullable
     */
    path?: string | null
    /**
     * For open_page and open_url, the button text. Null for other actions.
     * @nullable
     */
    button_text?: string | null
    /**
     * For open_url, the posthog.com page to open in a new tab. Null for other actions.
     * @nullable
     */
    url?: string | null
}

export interface SeasonalChoiceApi {
    /** Stable key of the choice within its item, such as insight:abc123. */
    key: string
    /** Name of the thing to act on, such as an insight or a flag. */
    title: string
    /** Short note on why it is listed or its state, such as Pinned. */
    detail: string
    /** The path inside the project to open for this choice. */
    path: string
    /** The button text, or the state to show when the choice is done. */
    button_text: string
    /** Whether this choice is already done, such as an insight with an alert. */
    done: boolean
}

export interface SeasonalChecklistItemApi {
    /** Stable key of the item within its campaign. Progress is stored by this key. */
    key: string
    /** Short title of the item. */
    title: string
    /** One or two sentences on why the item matters. */
    description: string
    /** Icon to show next to the item, or null for none.
     *
     * * `bell` - Bell
     * * `bug` - Bug
     * * `check` - Check
     * * `flag` - Flag
     * * `graph` - Graph
     * * `laptop` - Laptop
     * * `message` - Message
     * * `notification` - Notification
     * * `plug` - Plug
     * * `pulse` - Pulse
     * * `rocket` - Rocket
     * * `server` - Server
     * * `sparkles` - Sparkles
     * * `toggle` - Toggle
     * * `warning` - Warning */
    icon: SeasonalItemIconEnumApi | null
    /** What the item's button does. */
    action: SeasonalActionApi
    /**
     * Whether PostHog can see the item is already done for this person. Null when it cannot tell, so the person ticks it.
     * @nullable
     */
    done: boolean | null
    /** Up to three specific things the item applies to, such as the person's key insights, each with its own page. Empty when the item has one action. */
    choices: SeasonalChoiceApi[]
    /**
     * Label for the collapsed list of choices, such as Your key insights. Null when the item has no choices.
     * @nullable
     */
    choices_title: string | null
}

export interface SeasonalChecklistApi {
    /** Key of the campaign. A new key starts everyone's progress again. */
    campaign: string
    /** Title of the checklist. */
    title: string
    /** Text under the title. */
    description: string
    /**
     * Why the person sees these items, or null.
     * @nullable
     */
    reason: string | null
    /**
     * Short badge next to the title, or null.
     * @nullable
     */
    badge: string | null
    /** Text in the speech bubble above the hedgehog. */
    bubble: string
    /** Title once every item is done. */
    done_title: string
    /** Text under the title once every item is done. */
    done_description: string
    /** Accessories the hedgehog wears, drawn in order. */
    accessories: HogAccessoryEnumApi[]
    /** Whether snow falls when the checklist opens and when it is finished. */
    snow: boolean
    /** Whether a string of lights runs along the top of the checklist. */
    lights: boolean
    /** Items in order. Items with a broken action are left out. */
    items: SeasonalChecklistItemApi[]
    /** Keys of the items the person ticked in this campaign, saved for them in this project. */
    completed_keys: string[]
    /** Whether the person chose not to see this checklist again. */
    dismissed: boolean
}

export interface SeasonalProgressApi {
    /**
     * Key of the active campaign. A request for another campaign returns 404.
     * @maxLength 100
     */
    campaign: string
    /**
     * Keys of every item the person ticked. Replaces the saved ticks; keys of items the campaign does not have are dropped. At most 20 keys.
     * @maxItems 20
     * @items.maxLength 100
     */
    completed_keys: string[]
    /** Whether the person chose not to see the checklist again. */
    dismissed: boolean
}

/**
 * * `not_started` - Not started
 * * `computing` - Computing
 * * `ready` - Ready
 * * `failed` - Failed
 */
export type WrappedStatusEnumApi = (typeof WrappedStatusEnumApi)[keyof typeof WrappedStatusEnumApi]

export const WrappedStatusEnumApi = {
    NotStarted: 'not_started',
    Computing: 'computing',
    Ready: 'ready',
    Failed: 'failed',
} as const

export interface WrappedLineApi {
    /** What Max says, as at most 2 rows separated by a newline, each at most 42 characters. */
    text: string
    /** How long the line stays on screen, in milliseconds. With a recording, its length plus a short pause. */
    durationMs: number
    /** Key of the line's recording. Pass it as `line` to the audio endpoint. Absent when the line has no recording. */
    audio?: string
}

export interface WrappedCardApi {
    /** Small text above the value. */
    title: string
    /** The large text of the card. */
    value: string
    /** Small text below the value. */
    caption: string
}

export interface WrappedOutroApi {
    /** What Max says, as at most 2 rows separated by a newline, each at most 42 characters. */
    text: string
    /** How long the line stays on screen, in milliseconds. With a recording, its length plus a short pause. */
    durationMs: number
    /** Key of the line's recording. Pass it as `line` to the audio endpoint. Absent when the line has no recording. */
    audio?: string
    /** The line Max says on the way to the closing card. */
    leadIn: WrappedLineApi
    /** The closing card. */
    card: WrappedCardApi
}

/**
 * * `ridge` - ridge
 * * `river` - river
 * * `flags` - flags
 * * `dunes` - dunes
 * * `storm` - storm
 * * `tide` - tide
 * * `fireflies` - fireflies
 * * `aurora` - aurora
 * * `constellation` - constellation
 */
export type WrappedSceneTypeEnumApi = (typeof WrappedSceneTypeEnumApi)[keyof typeof WrappedSceneTypeEnumApi]

export const WrappedSceneTypeEnumApi = {
    Ridge: 'ridge',
    River: 'river',
    Flags: 'flags',
    Dunes: 'dunes',
    Storm: 'storm',
    Tide: 'tide',
    Fireflies: 'fireflies',
    Aurora: 'aurora',
    Constellation: 'constellation',
} as const

/**
 * * `compact` - compact
 * * `grouped` - grouped
 * * `percent` - percent
 */
export type WrappedHeadlineFormatEnumApi =
    (typeof WrappedHeadlineFormatEnumApi)[keyof typeof WrappedHeadlineFormatEnumApi]

export const WrappedHeadlineFormatEnumApi = {
    Compact: 'compact',
    Grouped: 'grouped',
    Percent: 'percent',
} as const

export interface WrappedHeadlineApi {
    /** Name of the product or topic the scene is about. */
    label: string
    /** The scene's main number. A percentage when `format` is `percent`. */
    value: number
    /** How to show `value`: `compact` as 1.2M, `grouped` as 1,234,567, `percent` as 62%.
     *
     * * `compact` - compact
     * * `grouped` - grouped
     * * `percent` - percent */
    format: WrappedHeadlineFormatEnumApi
    /** What the number counts, to show after it. */
    caption: string
}

/**
 * * `series` - series
 * * `shares` - shares
 * * `ambient` - ambient
 */
export type WrappedChartKindEnumApi = (typeof WrappedChartKindEnumApi)[keyof typeof WrappedChartKindEnumApi]

export const WrappedChartKindEnumApi = {
    Series: 'series',
    Shares: 'shares',
    Ambient: 'ambient',
} as const

export interface WrappedChartPointApi {
    /** The month as `Jan`, or the first day of the week as `Jan 1`. */
    label: string
    /** The count in that month or week. */
    value: number
}

export interface WrappedChartHighlightApi {
    /** Index in `points` of the point to mark. */
    index: number
    /** Text to show at the marked point. */
    label: string
}

export interface WrappedChartShareApi {
    /** Name of the group. */
    label: string
    /** The group's share of the whole, in percent. */
    share: number
}

export interface WrappedChartApi {
    /** `series` has `points`, `unit` and sometimes `highlight`. `shares` has `items`. `ambient` has `intensity` and no data to draw.
     *
     * * `series` - series
     * * `shares` - shares
     * * `ambient` - ambient */
    kind: WrappedChartKindEnumApi
    /** What each point of a series counts. */
    unit?: string
    /** The points of a series, oldest first. */
    points?: WrappedChartPointApi[]
    /** The point of a series to mark. */
    highlight?: WrappedChartHighlightApi
    /** The groups of a shares chart, largest first. */
    items?: WrappedChartShareApi[]
    /** How strong an ambient scene's effect is, from 0 to 1. */
    intensity?: number
}

export interface WrappedSceneApi {
    /** The landscape the scene plays in.
     *
     * * `ridge` - ridge
     * * `river` - river
     * * `flags` - flags
     * * `dunes` - dunes
     * * `storm` - storm
     * * `tide` - tide
     * * `fireflies` - fireflies
     * * `aurora` - aurora
     * * `constellation` - constellation */
    type: WrappedSceneTypeEnumApi
    /** Key of what the scene's numbers are about, such as `web_analytics`. */
    product: string
    /** The scene's main number. */
    headline: WrappedHeadlineApi
    /** The line Max says on the way into the scene. */
    leadIn: WrappedLineApi
    /** The 2 lines Max says in the scene, in order. */
    narration: WrappedLineApi[]
    /** The data the landscape draws. */
    chart: WrappedChartApi
}

export interface WrappedScriptApi {
    /** Version of the script's shape. */
    version: number
    /** The year the script covers. */
    year: number
    /** The line Max opens with. */
    intro: WrappedLineApi
    /** The line Max closes with, its lead-in and the closing card. */
    outro: WrappedOutroApi
    /** One scene for each product the project used with data in the year, in play order. Empty when the project had none. */
    scenes: WrappedSceneApi[]
}

export interface WrappedApi {
    /** `not_started` when nobody asked for the project's Wrapped yet. `computing` while it is made: poll again every 3 seconds. `ready` when `script` can play. `failed` when the last attempt failed or stopped: start it again.
     *
     * * `not_started` - Not started
     * * `computing` - Computing
     * * `ready` - Ready
     * * `failed` - Failed */
    status: WrappedStatusEnumApi
    /** The year the Wrapped covers. */
    year: number
    /** What the player shows and says. Null unless the status is `ready`. */
    script: WrappedScriptApi | null
}

export type TodayHighlightsRetrieveParams = {
    /**
     * Retry failed sources. An active computation is reused.
     */
    refresh?: boolean
}

export type TodayReportsKeyClausesRetrieveParams = {
    /**
     * Whether to mark the impact sentence. Pass false when the page shows an impact number instead.
     */
    include_impact?: boolean
}

export type TodayWrappedAudioRetrieveParams = {
    /**
     * Key of the narration line, from the `audio` field of a line in the script.
     * @minLength 1
     * @pattern ^[a-z0-9-]{1,32}$
     */
    line: string
}
