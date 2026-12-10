import { type ReactElement, useMemo, useState } from 'react'
import { Keyboard, ScrollView, StyleSheet, Switch, Text, useWindowDimensions, View } from 'react-native'
import { Gesture, GestureDetector } from 'react-native-gesture-handler'
import { useReanimatedKeyboardAnimation } from 'react-native-keyboard-controller'
import { useMobileLiquidGlass } from '@/lib/featureFlags'
import {
    DEFAULT_LIVE_TRAFFIC_FILTERS,
    hasLiveTrafficFilters,
    type LiveTrafficFilters,
    normalizeLiveTrafficFilters,
} from '@/model/liveTrafficFilters'
import { BottomSheet } from '@/ui/BottomSheet'
import { Eyebrow } from '@/ui/Eyebrow'
import { FadeMask } from '@/ui/FadeMask'
import { GlassSurface } from '@/ui/GlassSurface'
import type { NativeGesture } from '@/ui/gestureTypes'
import { ChevronLeftIcon } from '@/ui/icons/ChevronLeftIcon'
import { ChevronRightIcon } from '@/ui/icons/ChevronRightIcon'
import { CloseIcon } from '@/ui/icons/CloseIcon'
import { RefreshIcon } from '@/ui/icons/RefreshIcon'
import { Pressable44 } from '@/ui/Pressable44'
import { type Segment, SegmentedPill } from '@/ui/SegmentedPill'
import { createStyles, useColors } from '@/ui/theme'
import { radii, type } from '@/ui/tokens'
import { useOverlayPane } from '@/ui/useOverlayPane'

import { trackLiveAudienceChanged } from './analytics'
import { LiveFilterFieldEditor } from './LiveFilterFieldEditor'
import { LiveFilterPicker } from './LiveFilterPicker'
import { LIVE_FILTER_FIELDS, type LiveFilterField, liveFilterValue } from './liveFilterLabels'
import { type LivePreference, useLivePreference } from './livePreference'

const AUDIENCES = [
    { key: 'all', label: 'All' },
    { key: 'web', label: 'Web' },
    { key: 'mobile', label: 'Mobile' },
] as const
const SECTIONS = [
    { label: 'Page location', fields: ['hostname', 'pathPrefix'] },
    { label: 'Traffic source', fields: ['channelType', 'referringDomain'] },
    { label: 'Visitor', fields: ['countryCode', 'deviceType'] },
] as const
// Groups and controls sit on translucent glass, so their fills are near-opaque rather than solid surface colors.
const GLASS_GROUP_FILL = { light: 'rgba(255,255,255,0.92)', dark: 'rgba(44,47,55,0.94)' } as const
const GLASS_BUTTON_FILL = { light: 'rgba(255,255,255,0.58)', dark: 'rgba(50,53,61,0.86)' } as const
const GLASS_SEGMENT_FILL = { light: '#FFFFFF', dark: '#4A4D57' } as const
const LIST_FADE_TOP = 8
const LIST_FADE_BOTTOM = 16

function GlassSegments({ segments }: { segments: Segment[] }): ReactElement {
    const styles = useStyles()
    const colors = useColors()
    return (
        <View style={styles.segments}>
            {segments.map((segment) => (
                <Pressable44
                    key={segment.key}
                    accessibilityLabel={segment.accessibilityLabel}
                    accessibilityRole={segment.accessibilityRole}
                    accessibilityState={{ selected: segment.selected }}
                    onPress={segment.onPress}
                    pressedBackground={segment.selected ? undefined : colors.pressOverlay}
                    hitSlop={{ top: 3, bottom: 3 }}
                    testID={segment.testID}
                    style={[styles.segment, segment.selected && styles.segmentOn]}
                >
                    {segment.children}
                </Pressable44>
            ))}
        </View>
    )
}

// A glass sheet floats at a medium height over Live, like a system sheet at its partial detent.
function useGlassSheetHeight(glass: boolean, editing: LiveFilterField | null): number | undefined {
    const { height } = useOverlayPane()
    const { fontScale } = useWindowDimensions()
    return glass && !editing && height >= 620 && fontScale <= 1.25 ? Math.max(400, height * 0.56) : undefined
}

interface HeadProps {
    glass: boolean
    editing: LiveFilterField | null
}

function HeadBack({
    glass,
    editing,
    onBack,
    onClose,
}: HeadProps & { onBack: () => void; onClose: () => void }): ReactElement | null {
    const colors = useColors()
    const styles = useStyles()
    if (!editing && !glass) {
        return null
    }
    return (
        <Pressable44
            onPress={editing ? onBack : onClose}
            accessibilityLabel={editing ? 'Back to Live filters' : 'Cancel'}
            pressedBackground={glass ? colors.pressOverlay : colors.pressed}
            style={[styles.back, glass && styles.roundAction]}
            testID={editing ? 'live-filter-back' : 'live-filter-close'}
        >
            {editing ? <ChevronLeftIcon size={15} color={colors.ink} /> : <CloseIcon size={20} color={colors.ink} />}
        </Pressable44>
    )
}

function ClearLabel({ glass, editing, canClear }: HeadProps & { canClear: boolean }): ReactElement {
    const colors = useColors()
    const styles = useStyles()
    if (glass) {
        return <RefreshIcon size={20} color={canClear ? colors.ink : colors.disabled} />
    }
    return <Text style={[styles.clearText, !canClear && styles.disabledText]}>{editing ? 'Clear' : 'Clear all'}</Text>
}

interface HeadClearProps extends HeadProps {
    visible: boolean
    canClear: boolean
    onClear: () => void
}

function HeadClear({ glass, editing, visible, canClear, onClear }: HeadClearProps): ReactElement | null {
    const colors = useColors()
    const styles = useStyles()
    if (!visible) {
        return glass ? <View style={styles.actionSpacer} /> : null
    }
    return (
        <Pressable44
            onPress={onClear}
            disabled={!canClear}
            accessibilityLabel={editing ? `Clear ${LIVE_FILTER_FIELDS[editing]}` : 'Clear all filters'}
            pressedBackground={glass ? colors.pressOverlay : colors.sunken}
            style={glass ? styles.roundAction : styles.clear}
            testID="live-filters-clear"
        >
            <ClearLabel glass={glass} editing={editing} canClear={canClear} />
        </Pressable44>
    )
}

function SectionLabel({ glass, children }: { glass: boolean; children: string }): ReactElement {
    const styles = useStyles()
    return glass ? <Text style={styles.groupLabel}>{children}</Text> : <Eyebrow>{children}</Eyebrow>
}

interface SwitchRowProps {
    glass: boolean
    label: string
    hint: string
    value: boolean
    onValueChange: (value: boolean) => void
    testID: string
}

function SwitchRow({ glass, label, hint, value, onValueChange, testID }: SwitchRowProps): ReactElement {
    const colors = useColors()
    const styles = useStyles()
    return (
        <View style={[styles.switchRow, glass && styles.glassSwitchRow]}>
            <View style={styles.switchLabel}>
                <Text style={[styles.label, glass && styles.glassLabel]}>{label}</Text>
                <Text style={styles.hint}>{hint}</Text>
            </View>
            <Switch
                accessibilityLabel={label}
                value={value}
                onValueChange={onValueChange}
                trackColor={{ true: colors.switchOn, false: colors.switchOff }}
                thumbColor={colors.white}
                testID={testID}
            />
        </View>
    )
}

interface FieldRowProps {
    glass: boolean
    field: LiveFilterField
    index: number
    draft: LiveTrafficFilters
    onEdit: (field: LiveFilterField) => void
}

function FieldRow({ glass, field, index, draft, onEdit }: FieldRowProps): ReactElement {
    const colors = useColors()
    const styles = useStyles()
    const current = liveFilterValue(field, draft)
    const shown = current || 'Any'
    return (
        <Pressable44
            onPress={() => onEdit(field)}
            accessibilityLabel={`${LIVE_FILTER_FIELDS[field]}, ${shown}`}
            style={[styles.row, glass ? styles.glassRow : index > 0 && styles.divider]}
            pressedBackground={glass ? colors.pressOverlay : colors.pressed}
            hitSlop={0}
            testID={`live-filter-edit-${field}`}
        >
            {glass && index > 0 ? <View style={styles.glassDivider} /> : null}
            <Text style={[styles.rowTitle, glass && styles.glassLabel]}>{LIVE_FILTER_FIELDS[field]}</Text>
            <Text numberOfLines={2} style={[styles.value, glass && styles.glassValue, !!current && styles.activeValue]}>
                {shown}
            </Text>
            <ChevronRightIcon size={12} color={colors.tertiary} />
        </Pressable44>
    )
}

/** On glass, the list fades out at its edges instead of ending in a hard cut under the head and footer. */
function ListFrame({ glass, children }: { glass: boolean; children: ReactElement }): ReactElement {
    const styles = useStyles()
    if (!glass) {
        return children
    }
    return (
        <FadeMask top={LIST_FADE_TOP} bottom={LIST_FADE_BOTTOM} style={styles.scroll}>
            {children}
        </FadeMask>
    )
}

interface FilterListProps {
    glass: boolean
    audience: LivePreference
    onAudience: (audience: LivePreference) => void
    draft: LiveTrafficFilters
    onDraft: (draft: LiveTrafficFilters) => void
    showBanner: boolean
    onShowBanner: (show: boolean) => void
    onEdit: (field: LiveFilterField) => void
    gesture: NativeGesture
}

function FilterList({
    glass,
    audience,
    onAudience,
    draft,
    onDraft,
    showBanner,
    onShowBanner,
    onEdit,
    gesture,
}: FilterListProps): ReactElement {
    const styles = useStyles()
    const segments: Segment[] = AUDIENCES.map(({ key, label }) => ({
        key,
        selected: audience === key,
        accessibilityLabel: label,
        accessibilityRole: 'radio',
        onPress: () => onAudience(key),
        testID: `live-filter-${key}`,
        children: (
            <Text style={glass ? [styles.segmentLabel, audience === key && styles.segmentLabelOn] : styles.label}>
                {label}
            </Text>
        ),
    }))
    return (
        <ListFrame glass={glass}>
            <GestureDetector gesture={gesture}>
                <ScrollView
                    style={styles.scroll}
                    contentContainerStyle={[styles.sections, glass && styles.glassSections]}
                    testID="live-filter-list"
                >
                    <View style={styles.section}>
                        <SectionLabel glass={glass}>Platform</SectionLabel>
                        {glass ? <GlassSegments segments={segments} /> : <SegmentedPill segments={segments} />}
                    </View>
                    <SwitchRow
                        glass={glass}
                        label="Exclude bot traffic"
                        hint="Hide events PostHog identifies as bots."
                        value={draft.excludeBots}
                        onValueChange={(excludeBots) => onDraft({ ...draft, excludeBots })}
                        testID="live-filter-bots"
                    />
                    {SECTIONS.map(({ label, fields }) => (
                        <View style={styles.section} key={label}>
                            <SectionLabel glass={glass}>{label}</SectionLabel>
                            <View style={[styles.group, glass && styles.glassGroup]}>
                                {fields.map((field, index) => (
                                    <FieldRow
                                        key={field}
                                        glass={glass}
                                        field={field}
                                        index={index}
                                        draft={draft}
                                        onEdit={onEdit}
                                    />
                                ))}
                            </View>
                        </View>
                    ))}
                    <SwitchRow
                        glass={glass}
                        label="Show filter banner"
                        hint="Show active filters at the top of Live."
                        value={showBanner}
                        onValueChange={onShowBanner}
                        testID="live-filter-show-banner"
                    />
                </ScrollView>
            </GestureDetector>
        </ListFrame>
    )
}

interface FilterFooterProps {
    glass: boolean
    onCancel: () => void
    onApply: () => void
}

function FilterFooter({ glass, onCancel, onApply }: FilterFooterProps): ReactElement {
    const colors = useColors()
    const styles = useStyles()
    const applyButton = (
        <Pressable44
            onPress={onApply}
            style={[styles.button, glass ? styles.applyGlassButton : styles.apply]}
            pressedBackground={glass ? colors.pressOverlay : colors.inkHover}
            testID="live-filters-apply"
        >
            <Text style={[styles.applyText, glass && styles.applyGlassText]}>Apply filters</Text>
        </Pressable44>
    )
    if (glass) {
        return (
            <View style={[styles.footer, styles.glassFooter]}>
                <GlassSurface radius={26} variant="accent" interactive style={styles.applyGlass}>
                    {applyButton}
                </GlassSurface>
            </View>
        )
    }
    return (
        <View style={styles.footer}>
            <Pressable44 onPress={onCancel} style={[styles.button, styles.cancel]} pressedBackground={colors.sunken}>
                <Text style={styles.label}>Cancel</Text>
            </Pressable44>
            {applyButton}
        </View>
    )
}

export function LiveFilterSheet({ onClose }: { onClose: () => void }): ReactElement {
    const { preference, trafficFilters, showFilterBanner, setLiveFilters } = useLivePreference()
    const [audience, setAudience] = useState(preference)
    const [draft, setDraft] = useState(trafficFilters)
    const [showBanner, setShowBanner] = useState(showFilterBanner)
    const [editing, setEditing] = useState<LiveFilterField | null>(null)
    const keyboard = useReanimatedKeyboardAnimation()
    const gesture = useMemo(() => Gesture.Native(), [])
    const styles = useStyles()
    const glass = useMobileLiquidGlass()
    const maxHeight = useGlassSheetHeight(glass, editing)
    const canClear = audience !== 'all' || hasLiveTrafficFilters(draft)
    const back = (): void => {
        Keyboard.dismiss()
        setEditing(null)
    }
    const close = (): void => {
        Keyboard.dismiss()
        onClose()
    }
    const apply = (): void => {
        if (audience !== preference) trackLiveAudienceChanged({ preference: audience })
        setLiveFilters(audience, draft, showBanner)
        close()
    }
    const clear = (): void => {
        if (editing) {
            setDraft({
                ...draft,
                [editing]: '',
                ...(editing === 'pathPrefix' ? { pathMode: 'exact' } : {}),
            })
            back()
        } else {
            setAudience('all')
            setDraft(DEFAULT_LIVE_TRAFFIC_FILTERS)
        }
    }
    return (
        <BottomSheet
            visible
            onClose={editing ? back : close}
            paddingHorizontal={glass ? 16 : 20}
            keyboardHeight={keyboard.height}
            scrollGesture={gesture}
            dragResetKey={editing}
            glass={glass}
            hideTabBar={glass}
            maxHeight={maxHeight}
            accessibilityLabel={editing ? LIVE_FILTER_FIELDS[editing] : 'Live filters'}
            testID="live-filter-sheet"
        >
            <View style={[styles.head, glass && styles.glassHead]}>
                <HeadBack glass={glass} editing={editing} onBack={back} onClose={close} />
                <Text style={[styles.title, glass && styles.glassTitle]} accessibilityRole="header">
                    {editing ? LIVE_FILTER_FIELDS[editing] : 'Live filters'}
                </Text>
                <HeadClear
                    glass={glass}
                    editing={editing}
                    visible={!editing || !!draft[editing]}
                    canClear={canClear}
                    onClear={clear}
                />
            </View>
            {editing === 'countryCode' || editing === 'deviceType' || editing === 'channelType' ? (
                <LiveFilterPicker
                    key={editing}
                    field={editing}
                    value={draft[editing] ?? ''}
                    gesture={gesture}
                    onChoose={(value) => {
                        setDraft({ ...draft, [editing]: value })
                        back()
                    }}
                />
            ) : editing ? (
                <LiveFilterFieldEditor
                    key={editing}
                    field={editing}
                    filters={draft}
                    gesture={gesture}
                    onSave={(value, pathMode) => {
                        setDraft(
                            normalizeLiveTrafficFilters({
                                ...draft,
                                [editing]: value,
                                ...(editing === 'pathPrefix' ? { pathMode } : {}),
                            })
                        )
                        back()
                    }}
                />
            ) : (
                <>
                    <FilterList
                        glass={glass}
                        audience={audience}
                        onAudience={setAudience}
                        draft={draft}
                        onDraft={setDraft}
                        showBanner={showBanner}
                        onShowBanner={setShowBanner}
                        onEdit={setEditing}
                        gesture={gesture}
                    />
                    <FilterFooter glass={glass} onCancel={close} onApply={apply} />
                </>
            )}
        </BottomSheet>
    )
}

const useStyles = createStyles(({ colors, scheme }) => ({
    head: { flexDirection: 'row', alignItems: 'center', gap: 8, minHeight: 44, marginTop: 6 },
    glassHead: { minHeight: 48, marginTop: 2, marginHorizontal: -4 },
    title: { ...type.sheetTitleLarge, color: colors.ink, flex: 1 },
    glassTitle: { ...type.sheetTitle, textAlign: 'center' },
    back: { minWidth: 36, minHeight: 44, justifyContent: 'center', alignItems: 'center', borderRadius: radii.pill },
    clear: { minHeight: 44, paddingHorizontal: 8, borderRadius: radii.pill, justifyContent: 'center' },
    clearText: { ...type.buttonSmall, color: colors.ink },
    roundAction: {
        width: 44,
        height: 44,
        alignItems: 'center',
        justifyContent: 'center',
        borderRadius: 22,
        backgroundColor: GLASS_BUTTON_FILL[scheme],
        borderWidth: StyleSheet.hairlineWidth,
        borderColor: `${colors.border}CC`,
        boxShadow: '0px 4px 12px -4px rgba(0,0,0,0.16)',
    },
    actionSpacer: { width: 44 },
    disabledText: { color: colors.disabled },
    scroll: { flexGrow: 0, flexShrink: 1 },
    sections: { paddingTop: 10, paddingBottom: 4, gap: 14 },
    glassSections: { paddingTop: LIST_FADE_TOP, paddingBottom: LIST_FADE_BOTTOM, gap: 12 },
    section: { gap: 7 },
    switchRow: { flexDirection: 'row', alignItems: 'center', gap: 12, paddingHorizontal: 2, paddingVertical: 4 },
    glassSwitchRow: {
        minHeight: 44,
        paddingVertical: 10,
        paddingLeft: 16,
        paddingRight: 14,
        borderRadius: radii.softCard,
        backgroundColor: GLASS_GROUP_FILL[scheme],
        borderWidth: StyleSheet.hairlineWidth,
        borderColor: `${colors.border}CC`,
    },
    switchLabel: { flex: 1, gap: 3 },
    label: { ...type.buttonSmall, color: colors.ink },
    hint: { ...type.meta, color: colors.secondary },
    glassLabel: { ...type.body, fontWeight: '400', color: colors.ink },
    groupLabel: { fontSize: 13, lineHeight: 17, fontWeight: '500', color: colors.secondary, marginHorizontal: 6 },
    group: { borderWidth: 1, borderColor: colors.hairline, borderRadius: radii.card, overflow: 'hidden' },
    glassGroup: {
        borderRadius: radii.softCard,
        borderWidth: StyleSheet.hairlineWidth,
        borderColor: `${colors.border}CC`,
        backgroundColor: GLASS_GROUP_FILL[scheme],
    },
    glassRow: { paddingLeft: 16, paddingRight: 14, paddingVertical: 10 },
    glassDivider: {
        position: 'absolute',
        top: 0,
        left: 16,
        right: 14,
        height: StyleSheet.hairlineWidth,
        backgroundColor: colors.border,
    },
    row: {
        flexDirection: 'row',
        gap: 8,
        alignItems: 'center',
        minHeight: 44,
        paddingHorizontal: 12,
        paddingVertical: 8,
    },
    divider: { borderTopWidth: 1, borderColor: colors.rowDivider },
    rowTitle: { ...type.bodySmallStrong, color: colors.ink, flexShrink: 1 },
    value: { ...type.metaSmall, color: colors.secondary, textAlign: 'right', flex: 1 },
    glassValue: { ...type.body, marginRight: 4 },
    activeValue: { color: colors.blue },
    footer: { flexDirection: 'row', gap: 10, paddingTop: 16 },
    glassFooter: { paddingTop: 8 },
    button: { minHeight: 46, borderRadius: radii.pill, alignItems: 'center', justifyContent: 'center' },
    cancel: { flex: 1, borderWidth: 1, borderColor: colors.border },
    apply: { flex: 2, backgroundColor: colors.ink },
    applyText: { ...type.button, color: colors.onInk },
    applyGlass: { flex: 1 },
    applyGlassButton: { minHeight: 52, paddingHorizontal: 12, paddingVertical: 6 },
    applyGlassText: { ...type.buttonLarge, color: colors.onAccent },
    segments: {
        flexDirection: 'row',
        height: 40,
        padding: 3,
        borderRadius: 20,
        backgroundColor: `${colors.ink}12`,
    },
    segment: { flex: 1, borderRadius: 17, alignItems: 'center', justifyContent: 'center' },
    segmentOn: {
        backgroundColor: GLASS_SEGMENT_FILL[scheme],
        boxShadow: scheme === 'dark' ? '0px 2px 6px -1px rgba(0,0,0,0.4)' : '0px 2px 6px -1px rgba(0,0,0,0.14)',
    },
    segmentLabel: { ...type.bodySmallStrong, color: colors.secondary },
    segmentLabelOn: { color: colors.ink },
}))
