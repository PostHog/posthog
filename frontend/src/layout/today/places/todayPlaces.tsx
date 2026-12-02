import {
    IconBell,
    IconBolt,
    IconBook,
    IconBug,
    IconCake,
    IconCalendar,
    IconChat,
    IconCode,
    IconCoffee,
    IconCreditCard,
    IconDashboard,
    IconDatabase,
    IconDocument,
    IconFlag,
    IconFlask,
    IconFolder,
    IconGear,
    IconGlobe,
    IconGraph,
    IconHeadset,
    IconHeart,
    IconLaptop,
    IconLetter,
    IconLightBulb,
    IconList,
    IconLock,
    IconMap,
    IconMegaphone,
    IconNotebook,
    IconPeople,
    IconPiggyBank,
    IconPuzzle,
    IconPulse,
    IconRocket,
    IconServer,
    IconShield,
    IconSparkles,
    IconStack,
    IconStar,
    IconTarget,
    IconTestTube,
    IconWrench,
} from '@posthog/icons'

import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { urls } from 'scenes/urls'

import { getNavProductPages } from '~/layout/panel-layout/navbar/tabs/navProductItems'
import { iconForType } from '~/layout/panel-layout/ProjectTree/defaultTree'
import { splitPath } from '~/layout/panel-layout/ProjectTree/utils'
import { FileSystemIconType, FileSystemImport } from '~/queries/schema/schema-general'

import { IconTodayAnalytics } from '../rail-icons/IconTodayAnalytics'
import { IconTodayAutomate } from '../rail-icons/IconTodayAutomate'
import { IconTodayChats } from '../rail-icons/IconTodayChats'
import { IconTodayData } from '../rail-icons/IconTodayData'
import { IconTodayHome } from '../rail-icons/IconTodayHome'
import { IconTodayMonitor } from '../rail-icons/IconTodayMonitor'
import { IconTodayPeople } from '../rail-icons/IconTodayPeople'
import { IconTodayRelease } from '../rail-icons/IconTodayRelease'
import { AUTOMATE_PANE } from '../todayAutomate'
import { DATA_PANE } from '../todayData'
import { MONITOR_PANE } from '../todayMonitor'
import { TodayProductPaneConfig, paneProducts } from '../todayPaneProducts'
import { todayRecordType } from '../todayRecordTypes'

export const TODAY_PLACE_ICONS: Record<string, () => JSX.Element> = {
    home: () => <IconTodayHome />,
    chats: () => <IconTodayChats />,
    analytics: () => <IconTodayAnalytics />,
    people: () => <IconTodayPeople />,
    release: () => <IconTodayRelease />,
    monitor: () => <IconTodayMonitor />,
    automate: () => <IconTodayAutomate />,
    data: () => <IconTodayData />,
    star: () => <IconStar />,
    bolt: () => <IconBolt />,
    bug: () => <IconBug />,
    flag: () => <IconFlag />,
    flask: () => <IconFlask />,
    rocket: () => <IconRocket />,
    heart: () => <IconHeart />,
    target: () => <IconTarget />,
    book: () => <IconBook />,
    globe: () => <IconGlobe />,
    letter: () => <IconLetter />,
    sparkles: () => <IconSparkles />,
    folder: () => <IconFolder />,
    bell: () => <IconBell />,
    code: () => <IconCode />,
    shield: () => <IconShield />,
    stack: () => <IconStack />,
    dashboard: () => <IconDashboard />,
    list: () => <IconList />,
    persons: () => <IconPeople />,
    database: () => <IconDatabase />,
    graph: () => <IconGraph />,
    pulse: () => <IconPulse />,
    chat: () => <IconChat />,
    bulb: () => <IconLightBulb />,
    calendar: () => <IconCalendar />,
    cake: () => <IconCake />,
    megaphone: () => <IconMegaphone />,
    wrench: () => <IconWrench />,
    testtube: () => <IconTestTube />,
    laptop: () => <IconLaptop />,
    card: () => <IconCreditCard />,
    notebook: () => <IconNotebook />,
    piggy: () => <IconPiggyBank />,
    coffee: () => <IconCoffee />,
    puzzle: () => <IconPuzzle />,
    lock: () => <IconLock />,
    document: () => <IconDocument />,
    map: () => <IconMap />,
    headset: () => <IconHeadset />,
    server: () => <IconServer />,
    gear: () => <IconGear />,
}

export type TodayPlaceIconKey = keyof typeof TODAY_PLACE_ICONS

export function TodayPlaceIcon({ icon }: { icon: string }): JSX.Element {
    return (TODAY_PLACE_ICONS[icon] ?? TODAY_PLACE_ICONS.folder)()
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

export interface TodayPlace {
    id: string
    name: string
    icon: string
    builtin?: string
    homeHref?: string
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
    const iconType = item.iconType ?? (item.type ? (todayRecordType(item.type).iconType ?? item.type.split('/')[0]) : undefined)
    return iconForType(iconType as FileSystemIconType | undefined, item.iconColor)
}

export function placeItemMeta(item: TodayPlaceLink): string | undefined {
    return item.type ? todayRecordType(item.type).label : undefined
}

export function placePath(href: string): string {
    return removeProjectIdIfPresent(href.split(/[?#]/)[0]).replace(/\/$/, '') || '/'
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
        if ((path === pagePath || path.startsWith(`${pagePath}/`)) && pagePath.length > placePath(best?.href ?? '').length) {
            best = page
        }
    }
    return best
}

export function placeLinkMatches(link: TodayPlaceLink, href: string, type?: string): boolean {
    const linkPath = placePath(link.href)
    const path = placePath(href)
    if (linkPath !== '/' && (path === linkPath || path.startsWith(`${linkPath}/`))) {
        return true
    }
    if (!link.type && type && link.iconType) {
        const iconType = todayRecordType(type).iconType
        return !!iconType && iconType === link.iconType
    }
    return false
}

export function placeContains(place: TodayPlace, href: string, type?: string): boolean {
    return place.items.some((item) => item.kind === 'link' && placeLinkMatches(item, href, type))
}

export function placeMatchStrength(place: TodayPlace, href: string): number {
    const path = placePath(href)
    let strength = -1
    for (const item of place.items) {
        if (item.kind !== 'link') {
            continue
        }
        const linkPath = placePath(item.href)
        if (linkPath === path) {
            strength = Math.max(strength, linkPath.length + 1000)
        } else if (linkPath !== '/' && path.startsWith(`${linkPath}/`)) {
            strength = Math.max(strength, linkPath.length)
        }
    }
    return strength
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
    allProducts?: boolean
}

const PLACE_SEEDS: TodayPlaceSeed[] = [
    {
        builtin: 'home',
        name: 'Home',
        icon: 'home',
        homeHref: urls.projectHomepage(),
        items: homeItems,
        allProducts: true,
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
            ...pagesByUrl([
                ['replay', 'Session replay', 'session_replay'],
                ['heatmaps', 'Heatmaps', 'heatmap'],
            ]),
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

export function defaultPlaces(): TodayPlace[] {
    return PLACE_SEEDS.map((seed) => ({
        id: seed.builtin,
        name: seed.name,
        icon: seed.icon,
        builtin: seed.builtin,
        homeHref: seed.homeHref,
        items: seed.items().map(withId),
        showPinned: seed.showPinned ?? true,
        showRecents: true,
        allProducts: seed.allProducts,
    }))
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

export function readPlaceDrop(event: React.DragEvent): TodayPlaceDragItem | null {
    const raw = event.dataTransfer.getData(TODAY_PLACE_ITEM_MIME)
    if (raw) {
        try {
            return JSON.parse(raw) as TodayPlaceDragItem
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
    const page = productPageForHref(href)
    if (page && placePath(page.href ?? '') === placePath(href)) {
        return { item: productLink(page) }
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
