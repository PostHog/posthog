import './TaxonomyPicker.css'

import { type ComponentType, type ReactNode, useEffect, useMemo, useRef, useState } from 'react'

import {
    IconArrowRight,
    IconBolt,
    IconBuilding,
    IconCalculator,
    IconCalendar,
    IconClock,
    IconLetter,
    IconPeople,
    IconPerson,
    IconPlus,
    IconSearch,
    IconToggle,
} from '@posthog/icons'
import { Button, Input, Skeleton, Spinner, ToggleGroup, ToggleGroupItem } from '@posthog/quill'

import {
    ALL_TAB_ROWS,
    ALL_TAB_ROWS_SEARCHING,
    type RankedKind,
    type TaxonomyItem,
    type TaxonomyKind,
    type TaxonomyPick,
    type TaxonomyPickerVariant,
    type TaxonomyValue,
    type TaxonomyValueType,
    type TaxonomyValuesLoader,
    countUnitFor,
    formatCount,
    formatShare,
    rankKind,
} from './taxonomy'
import { useTaxonomy } from './useTaxonomy'
import { type LoadedValues, useTaxonomyValues } from './useTaxonomyValues'

export type TaxonomyPickerProps = {
    kinds: TaxonomyKind[]
    onPick: (pick: TaxonomyPick) => void
    variant?: TaxonomyPickerVariant
    placeholder?: string
    /** Keeps lists apart between projects. Lists with the same namespace are shared between pickers. */
    namespace?: string
    recentStorageKey?: string
    /** Top values for the details pane of the `split` variant. Left out, the pane shows the row alone. */
    loadValues?: TaxonomyValuesLoader
    startKind?: string
    /**
     * Picks a row with one of its values: a value in the details pane, or a loaded value that matches the search.
     * Left out, values are only shown.
     */
    onPickValue?: (pick: TaxonomyPick, value: string) => void
    /**
     * What the details pane shows once a row is picked, such as the rest of a condition. Returning nothing sends the
     * pick to `onPick` at once. Left out, every pick goes to `onPick`.
     */
    renderPicked?: (pick: TaxonomyPick, back: () => void) => ReactNode
    pickLabel?: (pick: TaxonomyPick) => string
}

const ALL = 'all'
const RECENT_LIMIT = 6
/** With nothing typed, the first rows load their values too, so a search finds values without a query. */
const PRELOADED_ROWS = 5
const VALUE_HIT_LIMIT = 4

type Row = TaxonomyPick & { value?: TaxonomyValue }

function sameItem(a: TaxonomyPick | undefined, b: TaxonomyPick | undefined): boolean {
    return !!a && !!b && a.kind === b.kind && a.item.key === b.item.key
}

/** Loaded values that match the search, the most common first. A date is compared as a range, so its values aren't. */
function valueHits(loaded: LoadedValues[], search: string, kind: string | undefined): Row[] {
    const term = search.trim().toLowerCase()
    if (!term) {
        return []
    }
    return loaded
        .filter(({ pick }) => pick.item.type !== 'DateTime' && (!kind || pick.kind === kind))
        .flatMap(({ pick, values }) =>
            values.filter((value) => value.value.toLowerCase().includes(term)).map((value) => ({ ...pick, value }))
        )
        .sort((a, b) => (b.value?.count ?? 0) - (a.value?.count ?? 0))
        .slice(0, VALUE_HIT_LIMIT)
}

const TYPE_ICONS: Record<TaxonomyValueType, ComponentType<{ className?: string }>> = {
    String: IconLetter,
    Numeric: IconCalculator,
    Boolean: IconToggle,
    DateTime: IconCalendar,
}

const KIND_ICONS: Record<NonNullable<TaxonomyKind['icon']>, ComponentType<{ className?: string }>> = {
    event: IconBolt,
    person: IconPerson,
    cohort: IconPeople,
    group: IconBuilding,
    session: IconClock,
}

const TYPE_NAMES: Record<TaxonomyValueType, string> = {
    String: 'Text',
    Numeric: 'Number',
    Boolean: 'True or false',
    DateTime: 'Date',
}

function readRecent(storageKey: string | undefined): Record<string, string[]> {
    if (!storageKey) {
        return {}
    }
    try {
        return JSON.parse(localStorage.getItem(storageKey) ?? '{}') ?? {}
    } catch {
        return {}
    }
}

function writeRecent(storageKey: string | undefined, recent: Record<string, string[]>): void {
    if (!storageKey) {
        return
    }
    try {
        localStorage.setItem(storageKey, JSON.stringify(recent))
    } catch {
        // Private windows and full storage forget recent picks, which only costs their order.
    }
}

type Group = { id: string; kind: TaxonomyKind; title?: string; items: TaxonomyItem[]; more?: number }

export function Coverage({ share, shareOf }: { share: number; shareOf?: string }): JSX.Element {
    return (
        <span
            className="TaxonomyPicker__coverage"
            title={shareOf ? `Set on ${formatShare(share)} of ${shareOf}` : undefined}
        >
            <span className="TaxonomyPicker__coverageTrack">
                <span className="TaxonomyPicker__coverageBar" style={{ width: `${Math.max(4, share * 100)}%` }} />
            </span>
            <span className="TaxonomyPicker__coverageValue">{formatShare(share)}</span>
        </span>
    )
}

const SKELETON_WIDTHS = ['55%', '35%', '70%', '45%']

function SkeletonRows({ withShare }: { withShare: boolean }): JSX.Element {
    return (
        <div aria-busy="true" aria-label="Loading">
            {SKELETON_WIDTHS.map((width) => (
                <div key={width} className="TaxonomyPicker__row TaxonomyPicker__row--skeleton">
                    <Skeleton className="TaxonomyPicker__rowIcon" />
                    <span className="TaxonomyPicker__rowText">
                        <Skeleton className="TaxonomyPicker__skeletonLabel" style={{ width }} />
                    </span>
                    {withShare && <Skeleton className="TaxonomyPicker__skeletonShare" />}
                </div>
            ))}
        </div>
    )
}

export function TaxonomyPicker({
    kinds,
    onPick,
    variant = 'sections',
    placeholder,
    namespace = 'default',
    recentStorageKey,
    loadValues,
    startKind,
    onPickValue,
    renderPicked,
    pickLabel,
}: TaxonomyPickerProps): JSX.Element {
    const [search, setSearch] = useState('')
    const [tab, setTab] = useState(startKind ?? (kinds.length > 1 ? ALL : (kinds[0]?.id ?? ALL)))
    const [active, setActive] = useState(0)
    const [showFlags, setShowFlags] = useState(false)
    const [recent, setRecent] = useState(() => readRecent(recentStorageKey))
    // In the `split` variant a click selects a row and the details pane stays on it, so the pointer can cross other
    // rows on its way there. A second click, or Enter, picks it. `building` is a pick whose details pane asks for more.
    const [selected, setSelected] = useState<TaxonomyPick>()
    const [building, setBuilding] = useState<TaxonomyPick>()
    const { states, retry } = useTaxonomy(kinds, search, namespace)
    const listRef = useRef<HTMLDivElement>(null)
    const compact = variant === 'compact'
    const split = variant === 'split'
    const searching = search.trim() !== ''

    const ranked = useMemo(() => {
        const out: Record<string, RankedKind> = {}
        for (const kind of kinds) {
            const state = states[kind.id]
            out[kind.id] = rankKind(
                state.suggested,
                state.searched,
                search,
                recent[kind.id] ?? [],
                state.searchedFor,
                state.seen
            )
        }
        return out
    }, [kinds, states, search, recent])

    const groups: Group[] = []
    if (tab === ALL) {
        const rows = searching ? ALL_TAB_ROWS_SEARCHING : ALL_TAB_ROWS
        for (const kind of kinds) {
            const { recent: picked, seen, other } = ranked[kind.id]
            const items = [...picked, ...seen, ...other]
            groups.push({
                id: kind.id,
                kind,
                title: kind.label,
                items: items.slice(0, rows),
                more: items.length - rows,
            })
        }
    } else {
        const kind = kinds.find((candidate) => candidate.id === tab) ?? kinds[0]
        const { recent: picked, seen, other, flags } = ranked[kind.id]
        groups.push({ id: 'recent', kind, title: 'Recent', items: picked })
        groups.push({ id: 'seen', kind, title: kind.shareOf ? `Seen on ${kind.shareOf}` : undefined, items: seen })
        groups.push({ id: 'other', kind, title: 'Not seen recently', items: other })
        if (flags.length > 0) {
            groups.push({ id: 'flags', kind, title: 'Feature flags', items: showFlags ? flags : [] })
        }
    }
    const items: TaxonomyPick[] = groups.flatMap((group) => group.items.map((item) => ({ kind: group.kind.id, item })))
    const shown = split ? (building ?? selected ?? items[0]) : undefined
    const wanted = shown ? [shown, ...(searching ? [] : items.slice(0, PRELOADED_ROWS))] : []
    const values = useTaxonomyValues(split ? loadValues : undefined, namespace, wanted)
    const hits = onPickValue ? valueHits(values.loaded, search, tab === ALL ? undefined : tab) : []
    const rows: Row[] = [...hits, ...items]
    const current = rows[Math.min(active, rows.length - 1)]

    useEffect(() => {
        setActive(0)
        setSelected(undefined)
    }, [tab, search])
    useEffect(() => {
        listRef.current?.querySelector('[data-active="true"]')?.scrollIntoView({ block: 'nearest' })
    }, [active])

    const remember = (picked: TaxonomyPick): void => {
        const next = {
            ...recent,
            [picked.kind]: [
                picked.item.key,
                ...(recent[picked.kind] ?? []).filter((key) => key !== picked.item.key),
            ].slice(0, RECENT_LIMIT),
        }
        setRecent(next)
        writeRecent(recentStorageKey, next)
    }
    const back = (): void => setBuilding(undefined)
    const pick = (picked: TaxonomyPick): void => {
        remember(picked)
        if (renderPicked?.(picked, back)) {
            setSelected(picked)
            setBuilding(picked)
        } else {
            onPick(picked)
        }
    }
    const pickValue = (picked: TaxonomyPick, value: string): void => {
        remember(picked)
        onPickValue?.(picked, value)
    }
    const press = (row: Row): void => {
        const item = { kind: row.kind, item: row.item }
        if (row.value) {
            pickValue(item, row.value.value)
        } else {
            pick(item)
        }
    }
    const click = (row: TaxonomyPick): void => {
        if (split && !sameItem(selected, row)) {
            setSelected(row)
            setBuilding(undefined)
        } else {
            pick(row)
        }
    }
    const move = (step: number): void => {
        const next = Math.max(0, Math.min(rows.length - 1, active + step))
        setActive(next)
        const row = rows[next]
        // The keyboard has no other rows to cross, so the details pane follows it.
        if (split && row && !row.value) {
            setSelected({ kind: row.kind, item: row.item })
            setBuilding(undefined)
        }
    }

    const totalOf = (kindId: string): number => Math.max(ranked[kindId].total, states[kindId].total ?? 0)
    const countOf = (kindId: string): string | undefined =>
        states[kindId].loading ? undefined : formatCount(totalOf(kindId))

    let index = 0
    const renderRow = (kind: TaxonomyKind, item: TaxonomyItem): JSX.Element => {
        const rowIndex = index++
        const Icon = item.type ? TYPE_ICONS[item.type] : kind.icon ? KIND_ICONS[kind.icon] : TYPE_ICONS.String
        const isActive = rowIndex === active
        return (
            <button
                key={`${kind.id}:${item.key}`}
                type="button"
                role="option"
                aria-selected={isActive}
                data-active={isActive}
                data-selected={sameItem(selected, { kind: kind.id, item })}
                data-attr="dashboard-v2-taxonomy-option"
                className="TaxonomyPicker__row"
                onMouseEnter={() => setActive(rowIndex)}
                onFocus={() => setActive(rowIndex)}
                onClick={() => click({ kind: kind.id, item })}
                title={item.key}
            >
                <Icon className="TaxonomyPicker__rowIcon" />
                <span className="TaxonomyPicker__rowText">
                    <span className="TaxonomyPicker__rowLabel">{item.label}</span>
                    {item.label !== item.key && kind.icon !== 'cohort' && (
                        <span className="TaxonomyPicker__rowKey">{item.key}</span>
                    )}
                </span>
                {item.share !== undefined ? (
                    <Coverage share={item.share} shareOf={kind.shareOf} />
                ) : (
                    kind.shareOf &&
                    states[kind.id].seenLoading && <Skeleton className="TaxonomyPicker__skeletonShare" />
                )}
                {item.count !== undefined && (
                    <span className="TaxonomyPicker__rowCount">
                        {formatCount(item.count)}
                        {kind.countUnit && !compact ? ` ${countUnitFor(kind.countUnit, item.count)}` : ''}
                    </span>
                )}
            </button>
        )
    }

    const renderValueRow = (row: Row): JSX.Element => {
        const rowIndex = index++
        const isActive = rowIndex === active
        const kind = kinds.find((candidate) => candidate.id === row.kind)
        const Icon = row.item.type ? TYPE_ICONS[row.item.type] : kind?.icon ? KIND_ICONS[kind.icon] : TYPE_ICONS.String
        return (
            <button
                key={`${row.kind}:${row.item.key}=${row.value?.value}`}
                type="button"
                role="option"
                aria-selected={isActive}
                data-active={isActive}
                data-attr="dashboard-v2-taxonomy-value-option"
                className="TaxonomyPicker__row"
                onMouseEnter={() => setActive(rowIndex)}
                onFocus={() => setActive(rowIndex)}
                onClick={() => press(row)}
                title={`${row.item.label} is ${row.value?.value}`}
            >
                <Icon className="TaxonomyPicker__rowIcon" />
                <span className="TaxonomyPicker__rowText">
                    <span className="TaxonomyPicker__rowLabel">
                        <span className="TaxonomyPicker__rowProperty">{row.item.label} is </span>
                        {row.value?.value || '(empty)'}
                    </span>
                </span>
                {row.value?.count !== undefined && (
                    <span className="TaxonomyPicker__rowCount">{formatCount(row.value.count)}</span>
                )}
            </button>
        )
    }
    const valuesSection = hits.length > 0 && (
        <section className="TaxonomyPicker__section">
            <div className="TaxonomyPicker__heading">Values</div>
            {hits.map(renderValueRow)}
        </section>
    )

    const status = (kind: TaxonomyKind): JSX.Element | null => {
        const state = states[kind.id]
        if (state.loading) {
            return <SkeletonRows withShare={!!kind.shareOf} />
        }
        if (state.failed && state.suggested.length === 0) {
            return (
                <div className="TaxonomyPicker__status">
                    Couldn't load {kind.label.toLowerCase()}.
                    <Button size="sm" variant="outline" onClick={retry} data-attr="dashboard-v2-taxonomy-retry">
                        Try again
                    </Button>
                </div>
            )
        }
        if (ranked[kind.id].total === 0 && !state.searching && !state.searchFailed) {
            return (
                <div className="TaxonomyPicker__status">
                    {searching ? `Nothing matches “${search.trim()}”` : `No ${kind.label.toLowerCase()} yet`}
                </div>
            )
        }
        return searchingRow(kind)
    }

    const searchingRow = (kind: TaxonomyKind): JSX.Element | null => {
        const state = states[kind.id]
        if (state.searching) {
            return (
                <div className="TaxonomyPicker__status">
                    <Spinner className="TaxonomyPicker__spinner" /> Searching every {kind.shortLabel.toLowerCase()}{' '}
                    name…
                </div>
            )
        }
        if (state.searchFailed) {
            return (
                <div className="TaxonomyPicker__status">
                    Couldn't search all {kind.label.toLowerCase()}.
                    <Button size="sm" variant="outline" onClick={retry} data-attr="dashboard-v2-taxonomy-search-retry">
                        Try again
                    </Button>
                </div>
            )
        }
        return null
    }

    const activeKind = tab === ALL ? undefined : kinds.find((kind) => kind.id === tab)
    const shareOf = kinds.find((kind) => kind.shareOf)?.shareOf
    const sampling = (activeKind ? [activeKind] : kinds).some((kind) => states[kind.id].seenLoading)

    return (
        <div className={`TaxonomyPicker TaxonomyPicker--${variant}`} data-attr="dashboard-v2-taxonomy-picker">
            <div className="TaxonomyPicker__main">
                <div className="TaxonomyPicker__header">
                    <div className="TaxonomyPicker__search">
                        <IconSearch className="TaxonomyPicker__searchIcon" />
                        <Input
                            autoFocus
                            value={search}
                            className="TaxonomyPicker__searchInput"
                            placeholder={
                                placeholder ??
                                (activeKind ? `Search ${activeKind.label.toLowerCase()}` : 'Search everything')
                            }
                            onChange={(event) => setSearch(event.target.value)}
                            onKeyDown={(event) => {
                                if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
                                    event.preventDefault()
                                    move(event.key === 'ArrowDown' ? 1 : -1)
                                } else if (event.key === 'Enter' && current) {
                                    event.preventDefault()
                                    press(current)
                                }
                            }}
                            aria-label="Search"
                        />
                    </div>
                    {kinds.length > 1 && (
                        <ToggleGroup
                            size="sm"
                            variant="outline"
                            aria-label="Kind"
                            className="TaxonomyPicker__tabs w-full"
                            value={[tab]}
                            onValueChange={(next: string[]) => next[0] && setTab(next[0])}
                        >
                            {[ALL, ...kinds.map((kind) => kind.id)].map((id) => {
                                const kind = kinds.find((candidate) => candidate.id === id)
                                const count =
                                    id === ALL
                                        ? kinds.every((other) => !states[other.id].loading)
                                            ? formatCount(kinds.reduce((sum, other) => sum + totalOf(other.id), 0))
                                            : undefined
                                        : countOf(id)
                                return (
                                    <ToggleGroupItem
                                        key={id}
                                        value={id}
                                        className="TaxonomyPicker__tab min-w-0 flex-1"
                                        data-attr={`dashboard-v2-taxonomy-tab-${id}`}
                                    >
                                        {kind?.shortLabel ?? 'All'}
                                        {!compact &&
                                            (count === undefined ? (
                                                <Skeleton className="TaxonomyPicker__tabCountSkeleton" />
                                            ) : (
                                                <span className="TaxonomyPicker__tabCount">{count}</span>
                                            ))}
                                    </ToggleGroupItem>
                                )
                            })}
                        </ToggleGroup>
                    )}
                </div>
                <div
                    ref={listRef}
                    role="listbox"
                    aria-label={activeKind?.label ?? 'Everything'}
                    className="TaxonomyPicker__list"
                >
                    {valuesSection}
                    {tab === ALL
                        ? groups.map((group) => (
                              <section key={group.id} className="TaxonomyPicker__section">
                                  <div className="TaxonomyPicker__heading">
                                      {group.title}
                                      <span className="TaxonomyPicker__headingCount">{countOf(group.kind.id)}</span>
                                  </div>
                                  {group.items.map((item) => renderRow(group.kind, item))}
                                  {group.items.length === 0 ? status(group.kind) : searchingRow(group.kind)}
                                  {!!group.more && group.more > 0 && (
                                      <button
                                          type="button"
                                          className="TaxonomyPicker__more"
                                          onClick={() => setTab(group.kind.id)}
                                          data-attr="dashboard-v2-taxonomy-show-all"
                                      >
                                          Show all {formatCount(totalOf(group.kind.id))}{' '}
                                          {group.kind.label.toLowerCase()}
                                          <IconArrowRight />
                                      </button>
                                  )}
                              </section>
                          ))
                        : groups.map((group) =>
                              group.id === 'flags' ? (
                                  <section key={group.id} className="TaxonomyPicker__section">
                                      <button
                                          type="button"
                                          className="TaxonomyPicker__more"
                                          onClick={() => setShowFlags((value) => !value)}
                                      >
                                          {showFlags ? 'Hide' : 'Show'}{' '}
                                          {formatCount(ranked[group.kind.id].flags.length)} feature flag properties
                                      </button>
                                      {group.items.map((item) => renderRow(group.kind, item))}
                                  </section>
                              ) : (
                                  group.items.length > 0 && (
                                      <section key={group.id} className="TaxonomyPicker__section">
                                          {group.title &&
                                              groups.filter((other) => other.items.length > 0).length > 1 && (
                                                  <div className="TaxonomyPicker__heading">{group.title}</div>
                                              )}
                                          {group.items.map((item) => renderRow(group.kind, item))}
                                      </section>
                                  )
                              )
                          )}
                    {activeKind && (items.length === 0 ? status(activeKind) : searchingRow(activeKind))}
                </div>
                {!compact && shareOf && (
                    <div className="TaxonomyPicker__footer" aria-live="polite">
                        {sampling ? (
                            <>
                                <Spinner className="TaxonomyPicker__spinner" />
                                <span>Checking {shareOf} for how often each property is set…</span>
                            </>
                        ) : (
                            <span>% is how many {shareOf} have the property set</span>
                        )}
                    </div>
                )}
            </div>
            {variant === 'split' && (
                <aside className="TaxonomyPicker__details" aria-live="polite">
                    {building ? (
                        renderPicked?.(building, back)
                    ) : shown ? (
                        <Details
                            pick={shown}
                            kind={kinds.find((kind) => kind.id === shown.kind)}
                            values={loadValues ? values.valuesOf(shown) : undefined}
                            withValues={!!loadValues}
                            onPickValue={onPickValue && ((value) => pickValue(shown, value))}
                            pickLabel={pickLabel?.(shown) ?? 'Select'}
                            onPick={() => pick(shown)}
                        />
                    ) : (
                        <div className="TaxonomyPicker__status">Select a property to see its values</div>
                    )}
                </aside>
            )}
        </div>
    )
}

function Details({
    pick,
    kind,
    values: shown,
    withValues,
    onPickValue,
    pickLabel,
    onPick,
}: {
    pick: TaxonomyPick
    kind?: TaxonomyKind
    values: TaxonomyValue[] | null | undefined
    withValues: boolean
    onPickValue?: (value: string) => void
    pickLabel: string
    onPick: () => void
}): JSX.Element {
    const { item } = pick
    const TypeIcon = item.type ? TYPE_ICONS[item.type] : undefined
    const pickable = onPickValue && item.type !== 'DateTime' ? onPickValue : undefined
    const most = Math.max(1, ...(shown ?? []).map((value) => value.count ?? 0))
    return (
        <div className="TaxonomyPicker__detailsBody">
            <div className="TaxonomyPicker__detailsTitle">{item.label}</div>
            {item.label !== item.key && <div className="TaxonomyPicker__rowKey">{item.key}</div>}
            <div className="TaxonomyPicker__detailsMeta">
                {TypeIcon && item.type && (
                    <span>
                        <TypeIcon /> {TYPE_NAMES[item.type]}
                    </span>
                )}
                {kind && <span>{kind.label}</span>}
            </div>
            {item.share !== undefined && kind?.shareOf && (
                <div className="TaxonomyPicker__detailsMeta">
                    Set on {formatShare(item.share)} of {kind.shareOf}
                </div>
            )}
            {item.count !== undefined && (
                <div className="TaxonomyPicker__detailsMeta">
                    {item.count.toLocaleString()} {kind?.countUnit ? countUnitFor(kind.countUnit, item.count) : ''}
                </div>
            )}
            {withValues && (
                <>
                    <div className="TaxonomyPicker__heading">Top values</div>
                    {shown === undefined ? (
                        <div className="TaxonomyPicker__skeleton" aria-busy="true" aria-label="Loading">
                            {['80%', '55%', '65%', '40%'].map((width) => (
                                <Skeleton key={width} className="TaxonomyPicker__skeletonLabel" style={{ width }} />
                            ))}
                        </div>
                    ) : shown === null ? (
                        <div className="TaxonomyPicker__status">Couldn't load its values</div>
                    ) : shown.length === 0 ? (
                        <div className="TaxonomyPicker__status">No values to suggest</div>
                    ) : (
                        <ul className="TaxonomyPicker__values">
                            {shown.slice(0, 8).map((value) => {
                                const content = (
                                    <>
                                        <span
                                            className="TaxonomyPicker__valueBar"
                                            style={{ width: `${((value.count ?? 0) / most) * 100}%` }}
                                        />
                                        <span className="TaxonomyPicker__valueText">{value.value || '(empty)'}</span>
                                        {value.count !== undefined && (
                                            <span className="TaxonomyPicker__valueCount">
                                                {formatCount(value.count)}
                                            </span>
                                        )}
                                    </>
                                )
                                return (
                                    <li key={value.value}>
                                        {pickable ? (
                                            <button
                                                type="button"
                                                className="TaxonomyPicker__value TaxonomyPicker__value--pickable"
                                                title={`Add ${item.label} is ${value.value || '(empty)'}`}
                                                data-attr="dashboard-v2-taxonomy-value"
                                                onClick={() => pickable(value.value)}
                                            >
                                                {content}
                                                <IconPlus className="TaxonomyPicker__valueAdd" />
                                            </button>
                                        ) : (
                                            <span className="TaxonomyPicker__value">{content}</span>
                                        )}
                                    </li>
                                )
                            })}
                        </ul>
                    )}
                </>
            )}
            <Button
                size="sm"
                variant="outline"
                className="TaxonomyPicker__detailsPick"
                data-attr="dashboard-v2-taxonomy-pick"
                onClick={onPick}
            >
                {pickLabel}
            </Button>
        </div>
    )
}
