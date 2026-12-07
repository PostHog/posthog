import {
    IconBell,
    IconBolt,
    IconBook,
    IconBug,
    IconCake,
    IconCalendar,
    IconCode,
    IconCoffee,
    IconDashboard,
    IconFlask,
    IconFolder,
    IconGlobe,
    IconGraph,
    IconHeadset,
    IconHeart,
    IconLetter,
    IconLightBulb,
    IconList,
    IconLock,
    IconMegaphone,
    IconNotebook,
    IconPiggyBank,
    IconPuzzle,
    IconPulse,
    IconRocket,
    IconShield,
    IconSparkles,
    IconStack,
    IconStar,
    IconTarget,
    IconTestTube,
    IconWrench,
} from '@posthog/icons'

import type { FeatureFlagsSet } from 'lib/logic/featureFlagLogic'
import { isFileSystemImportShown } from 'lib/utils/fileSystemImportFlags'
import { removeProjectIdIfPresent, stripTrailingSlash } from 'lib/utils/kea-router'
import { urls } from 'scenes/urls'

import { getNavProductPages } from '~/layout/panel-layout/navbar/tabs/navProductItems'
import { iconForType } from '~/layout/panel-layout/ProjectTree/defaultTree'
import { splitPath } from '~/layout/panel-layout/ProjectTree/utils'
import { FileSystemIconType, FileSystemImport } from '~/queries/schema/schema-general'

import type { PlaceApi, PlaceItemApi } from 'products/today/frontend/generated/api.schemas'

import { IconTodayAnalytics } from '../rail-icons/IconTodayAnalytics'
import { IconTodayAutomate } from '../rail-icons/IconTodayAutomate'
import { IconTodayChats } from '../rail-icons/IconTodayChats'
import { IconTodayData } from '../rail-icons/IconTodayData'
import { IconTodayHogs } from '../rail-icons/IconTodayHogs'
import { IconTodayHome } from '../rail-icons/IconTodayHome'
import { IconTodayMonitor } from '../rail-icons/IconTodayMonitor'
import { IconTodayPeople } from '../rail-icons/IconTodayPeople'
import { IconTodayRelease } from '../rail-icons/IconTodayRelease'
import { AUTOMATE_PANE } from '../todayAutomate'
import { DATA_PANE } from '../todayData'
import { MONITOR_PANE } from '../todayMonitor'
import { isTodayPaneEnabled } from '../todayPaneFlags'
import { TodayProductPaneConfig, paneProducts } from '../todayPaneProducts'
import { todayRecordType } from '../todayRecordTypes'
import { TodayRailPane, railPaneForPath } from '../todayShellLogic'

export const TODAY_PLACE_ICONS: Record<string, { label: string; render: () => JSX.Element }> = {
    home: { label: 'Home', render: () => <IconTodayHome /> },
    chats: { label: 'Chats', render: () => <IconTodayChats /> },
    hogs: { label: 'Hogs', render: () => <IconTodayHogs /> },
    analytics: { label: 'Analytics', render: () => <IconTodayAnalytics /> },
    people: { label: 'People', render: () => <IconTodayPeople /> },
    release: { label: 'Release', render: () => <IconTodayRelease /> },
    monitor: { label: 'Monitor', render: () => <IconTodayMonitor /> },
    automate: { label: 'Automate', render: () => <IconTodayAutomate /> },
    data: { label: 'Data', render: () => <IconTodayData /> },
    star: { label: 'Star', render: () => <IconStar /> },
    bolt: { label: 'Bolt', render: () => <IconBolt /> },
    bug: { label: 'Bug', render: () => <IconBug /> },
    flask: { label: 'Flask', render: () => <IconFlask /> },
    rocket: { label: 'Rocket', render: () => <IconRocket /> },
    heart: { label: 'Heart', render: () => <IconHeart /> },
    target: { label: 'Target', render: () => <IconTarget /> },
    book: { label: 'Book', render: () => <IconBook /> },
    globe: { label: 'Globe', render: () => <IconGlobe /> },
    letter: { label: 'Letter', render: () => <IconLetter /> },
    sparkles: { label: 'Sparkles', render: () => <IconSparkles /> },
    folder: { label: 'Folder', render: () => <IconFolder /> },
    bell: { label: 'Bell', render: () => <IconBell /> },
    code: { label: 'Code', render: () => <IconCode /> },
    shield: { label: 'Shield', render: () => <IconShield /> },
    stack: { label: 'Stack', render: () => <IconStack /> },
    dashboard: { label: 'Dashboard', render: () => <IconDashboard /> },
    list: { label: 'List', render: () => <IconList /> },
    graph: { label: 'Graph', render: () => <IconGraph /> },
    pulse: { label: 'Pulse', render: () => <IconPulse /> },
    bulb: { label: 'Light bulb', render: () => <IconLightBulb /> },
    calendar: { label: 'Calendar', render: () => <IconCalendar /> },
    cake: { label: 'Cake', render: () => <IconCake /> },
    megaphone: { label: 'Megaphone', render: () => <IconMegaphone /> },
    wrench: { label: 'Wrench', render: () => <IconWrench /> },
    testtube: { label: 'Test tube', render: () => <IconTestTube /> },
    notebook: { label: 'Notebook', render: () => <IconNotebook /> },
    piggy: { label: 'Piggy bank', render: () => <IconPiggyBank /> },
    coffee: { label: 'Coffee', render: () => <IconCoffee /> },
    puzzle: { label: 'Puzzle', render: () => <IconPuzzle /> },
    lock: { label: 'Lock', render: () => <IconLock /> },
    headset: { label: 'Headset', render: () => <IconHeadset /> },
}

export function isPlaceIconKey(icon: unknown): icon is string {
    return typeof icon === 'string' && Object.prototype.hasOwnProperty.call(TODAY_PLACE_ICONS, icon)
}

export function TodayPlaceIcon({ icon }: { icon: string }): JSX.Element {
    return (isPlaceIconKey(icon) ? TODAY_PLACE_ICONS[icon] : TODAY_PLACE_ICONS.folder).render()
}

export interface TodayPlaceLink {
    id: string
    kind: 'link'
    href: string
    label: string
    type?: string
    iconType?: string
    iconColor?: FileSystemImport['iconColor']
    name?: string
    icon?: string
}

export interface TodayPlaceSection {
    id: string
    kind: 'section'
    label: string
}

export type TodayPlaceItem = TodayPlaceLink | TodayPlaceSection

export type TodayPlaceItemDraft = Omit<TodayPlaceLink, 'id'> | Omit<TodayPlaceSection, 'id'>

export type TodayPlaceLinkTarget = Omit<TodayPlaceLink, 'id' | 'kind' | 'name' | 'icon'>

export interface TodayPlace {
    id: string
    name: string
    icon: string
    builtin?: string
    homeHref?: string
    link?: TodayPlaceLinkTarget
    items: TodayPlaceItem[]
    showPinned: boolean
    showRecents: boolean
    allProducts?: boolean
}

export function newPlaceId(): string {
    return `p${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`
}

export function withId(draft: TodayPlaceItemDraft): TodayPlaceItem {
    return { ...draft, id: newPlaceId() } as TodayPlaceItem
}

export function placeItemLabel(item: TodayPlaceItem): string {
    return item.kind === 'section' ? item.label : item.name || item.label
}

export function placeItemIcon(item: TodayPlaceLink): JSX.Element {
    if (item.icon) {
        return <TodayPlaceIcon icon={item.icon} />
    }
    const page = item.iconType || item.type ? undefined : productPageForHref(item.href)
    const iconType =
        item.iconType ??
        (item.type ? (todayRecordType(item.type).iconType ?? item.type.split('/')[0]) : (page?.iconType ?? page?.type))
    return iconForType(iconType as FileSystemIconType | undefined, item.iconColor ?? page?.iconColor)
}

export function placeRailIcon(place: TodayPlace): JSX.Element {
    if (place.link) {
        return placeItemIcon({ ...place.link, id: place.id, kind: 'link', icon: place.icon || undefined })
    }
    return <TodayPlaceIcon icon={place.icon} />
}

export function placeItemMeta(item: TodayPlaceLink): string | undefined {
    return item.type ? todayRecordType(item.type).label : undefined
}

export function placeLinkAvailable(href: string, featureFlags: FeatureFlagsSet): boolean {
    const pane = railPaneForPath(href, featureFlags)
    if (pane && !isTodayPaneEnabled(pane, featureFlags)) {
        return false
    }
    const page = productPageForHref(href)
    return !page || isFileSystemImportShown(page, featureFlags, true)
}

export function placePath(href: string): string {
    return stripTrailingSlash(removeProjectIdIfPresent(href.split(/[?#]/)[0])) || '/'
}

export function productLink(page: FileSystemImport): Omit<TodayPlaceLink, 'id'> {
    return {
        kind: 'link',
        href: page.href ?? '',
        label: page.displayLabel || splitPath(page.path).at(-1) || page.path,
        iconType: page.iconType ?? page.type,
        iconColor: page.iconColor,
    }
}

export function productPageForHref(href: string): FileSystemImport | undefined {
    const path = placePath(href)
    let best: FileSystemImport | undefined
    for (const page of getNavProductPages()) {
        if (!page.href) {
            continue
        }
        const pagePath = placePath(page.href)
        if (pagePath === '/') {
            continue
        }
        if (
            (path === pagePath || path.startsWith(`${pagePath}/`)) &&
            pagePath.length > placePath(best?.href ?? '').length
        ) {
            best = page
        }
    }
    return best
}

export function linkMatchStrength(linkHref: string, path: string): number {
    const linkPath = placePath(linkHref)
    if (linkPath === path) {
        return linkPath.length + 1000
    }
    return linkPath !== '/' && path.startsWith(`${linkPath}/`) ? linkPath.length : -1
}

export function placeHasLink(place: TodayPlace, draft: TodayPlaceItemDraft): boolean {
    return (
        draft.kind === 'link' &&
        place.items.some(
            (item) =>
                item.kind === 'link' && placePath(item.href) === placePath(draft.href) && !item.type === !draft.type
        )
    )
}

export function recordDraft(record: { href: string; name: string; type: string }): TodayPlaceItemDraft {
    return { kind: 'link', href: record.href, label: record.name, type: record.type }
}

export function placeLinkMatches(link: TodayPlaceLink, href: string, type?: string): boolean {
    if (placePath(link.href) !== '/' && linkMatchStrength(link.href, placePath(href)) >= 0) {
        return true
    }
    if (!link.type && type && link.iconType) {
        const iconType = todayRecordType(type).iconType
        return !!iconType && iconType === link.iconType
    }
    return false
}

export const CHATS_PLACE = 'chats'
const HOGS_PLACE = 'hogs'

export function placeHoldsItems(place: TodayPlace): boolean {
    return !place.link && !place.builtin
}

export function placeCanDuplicate(place: TodayPlace): boolean {
    return !place.link && place.builtin !== CHATS_PLACE && place.builtin !== HOGS_PLACE
}

const PANE_PLACES: Partial<Record<string, { pane: TodayRailPane; roots: () => string[] }>> = {
    [CHATS_PLACE]: { pane: 'spaces', roots: () => ['/ai', '/spaces'] },
    [HOGS_PLACE]: { pane: 'hogs', roots: () => [urls.hogs()] },
}

export function placePane(place: TodayPlace | null | undefined): TodayRailPane | null {
    return (place?.builtin && PANE_PLACES[place.builtin]?.pane) || null
}

export function builtinPlaceAvailable(builtin: string | undefined, featureFlags: FeatureFlagsSet): boolean {
    const pane = builtin && PANE_PLACES[builtin]?.pane
    return !pane || isTodayPaneEnabled(pane, featureFlags)
}

export function placeAvailable(place: TodayPlace, featureFlags: FeatureFlagsSet): boolean {
    return place.link
        ? placeLinkAvailable(place.link.href, featureFlags)
        : builtinPlaceAvailable(place.builtin, featureFlags)
}

function isPanePlacePath(place: TodayPlace, path: string): boolean {
    const roots = (place.builtin && PANE_PLACES[place.builtin]?.roots()) || []
    return roots.some((root) => path === root || path.startsWith(`${root}/`))
}

export function placeContains(place: TodayPlace, href: string, type?: string): boolean {
    if (placePane(place)) {
        return isPanePlacePath(place, placePath(href))
    }
    return place.items.some((item) => item.kind === 'link' && placeLinkMatches(item, href, type))
}

export function placeMatchStrength(place: TodayPlace, href: string): number {
    const path = placePath(href)
    if (placePane(place)) {
        return isPanePlacePath(place, path) ? path.length + 1000 : -1
    }
    const links = place.link ? [place.link] : place.items.filter((item): item is TodayPlaceLink => item.kind === 'link')
    return Math.max(-1, ...links.map((link) => linkMatchStrength(link.href, path)))
}

function pagesByIconType(iconTypes: string[]): TodayPlaceItemDraft[] {
    const pages = getNavProductPages()
    return iconTypes.flatMap((iconType) => {
        const page = pages.find((candidate) => candidate.iconType === iconType && candidate.href)
        return page ? [productLink(page)] : []
    })
}

type UrlName = keyof typeof urls

function pagesByUrl(specs: [UrlName, string, string][]): TodayPlaceItemDraft[] {
    const pages = getNavProductPages()
    return specs.flatMap(([name, label, iconType]) => {
        const build = urls[name] as unknown as (() => string) | undefined
        let href: string
        try {
            href = typeof build === 'function' ? build() : ''
        } catch {
            return []
        }
        if (!href) {
            return []
        }
        const page = pages.find((candidate) => candidate.href && placePath(candidate.href) === placePath(href))
        return [page ? { ...productLink(page), href } : { kind: 'link' as const, href, label, iconType }]
    })
}

function section(label: string): TodayPlaceItemDraft {
    return { kind: 'section', label }
}

function fromPaneConfig(config: TodayProductPaneConfig): TodayPlaceItemDraft[] {
    const { lead, sections } = paneProducts(config)
    const link = (product: (typeof lead)[number]): TodayPlaceItemDraft => ({
        ...productLink(product.item),
        href: product.href,
        label: product.label,
    })
    return [
        ...lead.map(link),
        ...sections.flatMap(({ section: group, products }) =>
            products.length ? [section(group.label), ...products.map(link)] : []
        ),
    ]
}

function homeItems(): TodayPlaceItemDraft[] {
    const pages = getNavProductPages()
    const inbox = pages.find((page) => page.href === urls.inbox())
    const pulse = pages.find((page) => page.href === urls.pulse())
    return [
        { kind: 'link', href: urls.projectHomepage(), label: 'Today', icon: 'home' },
        ...(inbox ? [{ ...productLink(inbox), href: urls.inbox('reports'), label: 'Self-driving inbox' }] : []),
        ...(pulse ? [productLink(pulse)] : []),
    ]
}

interface TodayPlaceSeed {
    builtin: string
    name: string
    icon: string
    homeHref?: string
    items: () => TodayPlaceItemDraft[]
    showPinned?: boolean
    showRecents?: boolean
    allProducts?: boolean
}

export const PLACE_SEEDS: TodayPlaceSeed[] = [
    {
        builtin: 'home',
        name: 'Home',
        icon: 'home',
        homeHref: urls.projectHomepage(),
        items: homeItems,
        allProducts: true,
    },
    {
        builtin: CHATS_PLACE,
        name: 'Chats',
        icon: 'chats',
        items: () => [],
        showPinned: false,
        showRecents: false,
    },
    {
        builtin: HOGS_PLACE,
        name: 'Hogs',
        icon: 'hogs',
        homeHref: urls.hogs(),
        items: () => [],
        showPinned: false,
        showRecents: false,
    },
    {
        builtin: 'analytics',
        name: 'Analytics',
        icon: 'analytics',
        homeHref: urls.analyticsList(),
        items: () => [
            ...pagesByUrl([
                ['insights', 'Product analytics', 'product_analytics'],
                ['webAnalytics', 'Web analytics', 'web_analytics'],
                ['dashboards', 'Dashboards', 'dashboard'],
                ['notebooks', 'Notebooks', 'notebook'],
                ['sqlEditor', 'SQL editor', 'sql_editor'],
            ]),
            section('Behavior'),
            ...pagesByUrl([['replay', 'Session replay', 'session_replay']]),
            ...pagesByIconType(['replay_vision']),
            ...pagesByUrl([['heatmaps', 'Heatmaps', 'heatmap']]),
            ...pagesByIconType(['revenue_analytics_metadata']),
        ],
    },
    {
        builtin: 'people',
        name: 'People',
        icon: 'people',
        homeHref: urls.persons(),
        items: () => [
            ...pagesByUrl([
                ['persons', 'Persons', 'persons'],
                ['cohorts', 'Cohorts', 'cohort'],
                ['surveys', 'Surveys', 'survey'],
            ]),
            section('Support'),
            ...pagesByIconType(['conversations']),
        ],
    },
    {
        builtin: 'release',
        name: 'Release',
        icon: 'release',
        homeHref: urls.featureFlags(),
        items: () =>
            pagesByUrl([
                ['featureFlags', 'Feature flags', 'feature_flag'],
                ['experiments', 'Experiments', 'experiment'],
                ['earlyAccessFeatures', 'Early access features', 'early_access_feature'],
                ['releases', 'Releases', 'release'],
            ]),
    },
    {
        builtin: 'monitor',
        name: 'Monitor',
        icon: 'monitor',
        homeHref: urls.errorTracking(),
        items: () => fromPaneConfig(MONITOR_PANE),
    },
    {
        builtin: 'automate',
        name: 'Automate',
        icon: 'automate',
        homeHref: urls.workflows(),
        items: () => fromPaneConfig(AUTOMATE_PANE),
    },
    {
        builtin: 'data',
        name: 'Data',
        icon: 'data',
        homeHref: urls.sources(),
        items: () => fromPaneConfig(DATA_PANE),
        showPinned: false,
    },
]

function seedPlace(seed: TodayPlaceSeed): TodayPlace {
    return {
        id: seed.builtin,
        name: seed.name,
        icon: seed.icon,
        builtin: seed.builtin,
        homeHref: seed.homeHref,
        items: seed.items().map(withId),
        showPinned: seed.showPinned ?? true,
        showRecents: seed.showRecents ?? true,
        allProducts: seed.allProducts,
    }
}

export function defaultPlaces(): TodayPlace[] {
    return PLACE_SEEDS.map(seedPlace)
}

export function withBuiltinPlace(places: TodayPlace[], builtin: string): TodayPlace[] {
    const seed = PLACE_SEEDS.find((candidate) => candidate.builtin === builtin)
    if (!seed) {
        return places
    }
    const order = PLACE_SEEDS.map((candidate) => candidate.builtin)
    const rank = order.indexOf(builtin)
    const after = places.findLastIndex((place) => place.builtin && order.indexOf(place.builtin) < rank)
    return [...places.slice(0, after + 1), seedPlace(seed), ...places.slice(after + 1)]
}

export const TODAY_PLACE_ITEM_MIME = 'application/x-posthog-place-item'
export const TODAY_PLACE_MIME = 'application/x-posthog-place'

export interface TodayPlaceDragItem {
    item: TodayPlaceItemDraft
    fromPlaceId?: string
    itemId?: string
}

export function setPlaceItemDrag(event: React.DragEvent, drag: TodayPlaceDragItem): void {
    event.dataTransfer.effectAllowed = 'copyMove'
    event.dataTransfer.setData(TODAY_PLACE_ITEM_MIME, JSON.stringify(drag))
    if (drag.item.kind === 'link') {
        event.dataTransfer.setData('text/uri-list', new URL(drag.item.href, window.location.origin).toString())
        event.dataTransfer.setData('text/plain', drag.item.name || drag.item.label)
    }
}

export function isPlaceDrag(event: React.DragEvent): boolean {
    const types = Array.from(event.dataTransfer.types)
    return types.includes(TODAY_PLACE_ITEM_MIME) || types.includes(TODAY_PLACE_MIME) || types.includes('text/uri-list')
}

export function isPlaceReorder(event: React.DragEvent): boolean {
    return Array.from(event.dataTransfer.types).includes(TODAY_PLACE_MIME)
}

export const MAX_PLACE_HREF_LENGTH = 2000

function isInternalPath(href: unknown): href is string {
    return typeof href === 'string' && href.startsWith('/') && !href.startsWith('//') && !href.includes('\\')
}

function optionalString(value: unknown, max: number): string | undefined {
    return typeof value === 'string' && value.length <= max ? value : undefined
}

function validDragItem(value: unknown): TodayPlaceDragItem | null {
    if (!value || typeof value !== 'object') {
        return null
    }
    const { item, fromPlaceId, itemId } = value as Record<string, unknown>
    if (!item || typeof item !== 'object') {
        return null
    }
    const draft = item as Record<string, unknown>
    const label = optionalString(draft.label, 200)?.trim()
    if (!label) {
        return null
    }
    const source = {
        fromPlaceId: optionalString(fromPlaceId, 64),
        itemId: optionalString(itemId, 64),
    }
    if (draft.kind === 'section') {
        return { item: { kind: 'section', label }, ...source }
    }
    if (draft.kind !== 'link' || !isInternalPath(draft.href) || draft.href.length > MAX_PLACE_HREF_LENGTH) {
        return null
    }
    const iconColor = Array.isArray(draft.iconColor)
        ? draft.iconColor
              .filter((color): color is string => typeof color === 'string' && color.length <= MAX_PLACE_TEXT_LENGTH)
              .slice(0, 2)
        : undefined
    return {
        item: definedOnly({
            kind: 'link' as const,
            href: draft.href,
            label,
            type: optionalString(draft.type, 100),
            iconType: optionalString(draft.iconType, 100),
            iconColor: iconColor as TodayPlaceLink['iconColor'],
            name: optionalString(draft.name, 200),
            icon: isPlaceIconKey(draft.icon) ? draft.icon : undefined,
        }),
        ...source,
    }
}

export function readPlaceDrop(event: React.DragEvent): TodayPlaceDragItem | null {
    const raw = event.dataTransfer.getData(TODAY_PLACE_ITEM_MIME)
    if (raw) {
        try {
            return validDragItem(JSON.parse(raw))
        } catch {
            return null
        }
    }
    const uri = event.dataTransfer.getData('text/uri-list').split('\n')[0]?.trim()
    if (!uri) {
        return null
    }
    let url: URL
    try {
        url = new URL(uri, window.location.origin)
    } catch {
        return null
    }
    if (url.origin !== window.location.origin) {
        return null
    }
    const href = `${url.pathname}${url.search}`
    if (href.length > MAX_PLACE_HREF_LENGTH) {
        return null
    }
    const page = productPageForHref(href)
    if (page && placePath(page.href ?? '') === placePath(href)) {
        return { item: { ...productLink(page), href } }
    }
    const html = event.dataTransfer.getData('text/html')
    const text = html ? new DOMParser().parseFromString(html, 'text/html').body.textContent : ''
    const label = (text || event.dataTransfer.getData('text/plain') || href).trim().replace(/\s+/g, ' ').slice(0, 80)
    return {
        item: {
            kind: 'link',
            href,
            label: label.startsWith('http') ? (page ? productLink(page).label : href) : label,
            iconType: page?.iconType ?? page?.type,
            iconColor: page?.iconColor,
        },
    }
}

export function placeSeedFor(item: TodayPlaceItemDraft): { name: string; icon: string } {
    if (item.kind === 'section') {
        return { name: item.label, icon: 'folder' }
    }
    return { name: item.name || item.label, icon: item.icon ?? 'star' }
}

function definedOnly<T extends object>(value: T): T {
    return Object.fromEntries(Object.entries(value).filter(([, entry]) => entry !== undefined && entry !== null)) as T
}

function itemFromApi(item: PlaceItemApi): TodayPlaceItem {
    if (item.kind === 'section') {
        return { id: item.id, kind: 'section', label: item.label }
    }
    return definedOnly({
        id: item.id,
        kind: 'link' as const,
        href: item.href ?? '/',
        label: item.label,
        type: item.type ?? undefined,
        iconType: item.icon_type ?? undefined,
        iconColor: (item.icon_color ?? undefined) as TodayPlaceLink['iconColor'],
        name: item.name ?? undefined,
        icon: item.icon ?? undefined,
    })
}

const MAX_PLACE_TEXT_LENGTH = 200

function apiIconColor(colors: readonly string[] | undefined): string[] | null {
    const valid = colors?.filter((color) => color.length <= MAX_PLACE_TEXT_LENGTH).slice(0, 2)
    return valid?.length ? valid : null
}

function nonBlank(value: string | undefined | null): string | null {
    const trimmed = value?.trim().slice(0, MAX_PLACE_TEXT_LENGTH).trim()
    return trimmed ? trimmed : null
}

function itemToApi(item: TodayPlaceItem): PlaceItemApi {
    if (item.kind === 'section') {
        return { id: item.id, kind: 'section', label: nonBlank(item.label) ?? 'Section' }
    }
    return {
        id: item.id,
        kind: 'link',
        label: nonBlank(item.label) ?? item.href,
        href: item.href,
        type: item.type ?? null,
        icon_type: item.iconType ?? null,
        icon_color: apiIconColor(item.iconColor),
        name: nonBlank(item.name),
        icon: item.icon ?? null,
    }
}

export function placeFromApi(place: PlaceApi): TodayPlace {
    return definedOnly({
        id: place.id,
        name: place.name,
        icon: place.icon,
        builtin: place.builtin ?? undefined,
        homeHref: place.home_href ?? undefined,
        link: place.link
            ? definedOnly({
                  href: place.link.href,
                  label: nonBlank(place.link.label) ?? place.link.href,
                  type: place.link.type ?? undefined,
                  iconType: place.link.icon_type ?? undefined,
                  iconColor: (place.link.icon_color ?? undefined) as TodayPlaceLink['iconColor'],
              })
            : undefined,
        items: place.items.map(itemFromApi),
        showPinned: place.show_pinned,
        showRecents: place.show_recents,
        allProducts: place.all_products || undefined,
    })
}

export function placeToApi(place: TodayPlace): PlaceApi {
    return {
        id: place.id,
        name: nonBlank(place.name) ?? 'Untitled',
        icon: place.icon,
        builtin: place.builtin ?? null,
        home_href: place.homeHref ?? null,
        link: place.link
            ? {
                  href: place.link.href,
                  label: nonBlank(place.link.label) ?? place.link.href,
                  type: place.link.type ?? null,
                  icon_type: place.link.iconType ?? null,
                  icon_color: apiIconColor(place.link.iconColor),
              }
            : null,
        items: place.items.map(itemToApi),
        show_pinned: place.showPinned,
        show_recents: place.showRecents,
        all_products: !!place.allProducts,
    }
}
