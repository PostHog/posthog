import { type ReactElement, useMemo, useState } from 'react'
import { Keyboard, ScrollView, Switch, Text, useWindowDimensions, View } from 'react-native'
import { Gesture, GestureDetector } from 'react-native-gesture-handler'
import { useReanimatedKeyboardAnimation } from 'react-native-keyboard-controller'
import { useMobileLiquidGlass } from '@/lib/featureFlags'
import {
    DEFAULT_LIVE_TRAFFIC_FILTERS,
    hasLiveTrafficFilters,
    normalizeLiveTrafficFilters,
} from '@/model/liveTrafficFilters'
import { BottomSheet } from '@/ui/BottomSheet'
import { Eyebrow } from '@/ui/Eyebrow'
import { GlassSurface } from '@/ui/GlassSurface'
import { ChevronLeftIcon } from '@/ui/icons/ChevronLeftIcon'
import { ChevronRightIcon } from '@/ui/icons/ChevronRightIcon'
import { CloseIcon } from '@/ui/icons/CloseIcon'
import { RefreshIcon } from '@/ui/icons/RefreshIcon'
import { Pressable44 } from '@/ui/Pressable44'
import { SegmentedPill } from '@/ui/SegmentedPill'
import { createStyles, useColors } from '@/ui/theme'
import { radii, type } from '@/ui/tokens'
import { useOverlayPane } from '@/ui/useOverlayPane'

import { trackLiveAudienceChanged } from './analytics'
import { LiveFilterFieldEditor } from './LiveFilterFieldEditor'
import { LiveFilterPicker } from './LiveFilterPicker'
import { LIVE_FILTER_FIELDS, type LiveFilterField, liveFilterValue } from './liveFilterLabels'
import { useLivePreference } from './livePreference'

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

export function LiveFilterSheet({ onClose }: { onClose: () => void }): ReactElement {
    const { preference, trafficFilters, showFilterBanner, setLiveFilters } = useLivePreference()
    const [audience, setAudience] = useState(preference)
    const [draft, setDraft] = useState(trafficFilters)
    const [showBanner, setShowBanner] = useState(showFilterBanner)
    const [editing, setEditing] = useState<LiveFilterField | null>(null)
    const keyboard = useReanimatedKeyboardAnimation()
    const gesture = useMemo(() => Gesture.Native(), [])
    const colors = useColors()
    const styles = useStyles()
    const glass = useMobileLiquidGlass()
    const { height } = useOverlayPane()
    const { fontScale } = useWindowDimensions()
    const maxHeight = glass && !editing && height >= 620 && fontScale <= 1.25 ? Math.max(400, height * 0.56) : undefined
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
    const applyButton = (
        <Pressable44
            onPress={apply}
            style={[styles.button, glass ? styles.applyGlassButton : styles.apply]}
            pressedBackground={glass ? colors.pressOverlay : colors.inkHover}
            testID="live-filters-apply"
        >
            <Text style={[styles.applyText, glass && styles.applyGlassText]}>Apply filters</Text>
        </Pressable44>
    )
    return (
        <BottomSheet
            visible
            onClose={editing ? back : close}
            paddingHorizontal={20}
            keyboardHeight={keyboard.height}
            scrollGesture={gesture}
            dragResetKey={editing}
            glass={glass}
            maxHeight={maxHeight}
            accessibilityLabel={editing ? LIVE_FILTER_FIELDS[editing] : 'Live filters'}
            testID="live-filter-sheet"
        >
            <View style={styles.head}>
                {editing || glass ? (
                    <Pressable44
                        onPress={editing ? back : close}
                        accessibilityLabel={editing ? 'Back to Live filters' : 'Cancel'}
                        pressedBackground={colors.pressed}
                        style={[styles.back, glass && styles.roundAction]}
                        testID={editing ? 'live-filter-back' : 'live-filter-close'}
                    >
                        {editing ? (
                            <ChevronLeftIcon size={15} color={colors.ink} />
                        ) : (
                            <CloseIcon size={20} color={colors.ink} />
                        )}
                    </Pressable44>
                ) : null}
                <Text style={[styles.title, glass && styles.centerTitle]} accessibilityRole="header">
                    {editing ? LIVE_FILTER_FIELDS[editing] : 'Live filters'}
                </Text>
                {!editing || draft[editing] ? (
                    <Pressable44
                        onPress={() => {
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
                        }}
                        disabled={!canClear}
                        accessibilityLabel={editing ? `Clear ${LIVE_FILTER_FIELDS[editing]}` : 'Clear all filters'}
                        pressedBackground={colors.sunken}
                        style={glass ? styles.roundAction : styles.clear}
                        testID="live-filters-clear"
                    >
                        {glass ? (
                            <RefreshIcon size={20} color={canClear ? colors.ink : colors.disabled} />
                        ) : (
                            <Text style={[styles.clearText, !canClear && styles.disabledText]}>
                                {editing ? 'Clear' : 'Clear all'}
                            </Text>
                        )}
                    </Pressable44>
                ) : glass ? (
                    <View style={styles.actionSpacer} />
                ) : null}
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
                    <GestureDetector gesture={gesture}>
                        <ScrollView
                            style={styles.scroll}
                            contentContainerStyle={styles.sections}
                            testID="live-filter-list"
                        >
                            <View style={styles.section}>
                                <Eyebrow>Platform</Eyebrow>
                                <SegmentedPill
                                    segments={AUDIENCES.map(({ key, label }) => ({
                                        key,
                                        selected: audience === key,
                                        accessibilityLabel: label,
                                        accessibilityRole: 'radio',
                                        onPress: () => setAudience(key),
                                        testID: `live-filter-${key}`,
                                        children: <Text style={styles.label}>{label}</Text>,
                                    }))}
                                />
                            </View>
                            <View style={[styles.switchRow, glass && styles.glassSwitchRow]}>
                                <View style={styles.switchLabel}>
                                    <Text style={styles.label}>Exclude bot traffic</Text>
                                    <Text style={styles.hint}>Hide events PostHog identifies as bots.</Text>
                                </View>
                                <Switch
                                    accessibilityLabel="Exclude bot traffic"
                                    value={draft.excludeBots}
                                    onValueChange={(excludeBots) => setDraft({ ...draft, excludeBots })}
                                    trackColor={{ true: colors.switchOn, false: colors.switchOff }}
                                    thumbColor={colors.white}
                                    testID="live-filter-bots"
                                />
                            </View>
                            {SECTIONS.map(({ label, fields }) => (
                                <View style={styles.section} key={label}>
                                    <Eyebrow>{label}</Eyebrow>
                                    <View style={[styles.group, glass && styles.glassGroup]}>
                                        {fields.map((field, index) => {
                                            const current = liveFilterValue(field, draft)
                                            return (
                                                <Pressable44
                                                    key={field}
                                                    onPress={() => setEditing(field)}
                                                    accessibilityLabel={`${LIVE_FILTER_FIELDS[field]}, ${current || 'Any'}`}
                                                    style={[styles.row, index > 0 && styles.divider]}
                                                    pressedBackground={colors.pressed}
                                                    hitSlop={0}
                                                    testID={`live-filter-edit-${field}`}
                                                >
                                                    <Text style={styles.rowTitle}>{LIVE_FILTER_FIELDS[field]}</Text>
                                                    <Text
                                                        numberOfLines={2}
                                                        style={[styles.value, !!current && styles.activeValue]}
                                                    >
                                                        {current || 'Any'}
                                                    </Text>
                                                    <ChevronRightIcon size={12} color={colors.tertiary} />
                                                </Pressable44>
                                            )
                                        })}
                                    </View>
                                </View>
                            ))}
                            <View style={[styles.switchRow, glass && styles.glassSwitchRow]}>
                                <View style={styles.switchLabel}>
                                    <Text style={styles.label}>Show filter banner</Text>
                                    <Text style={styles.hint}>Show active filters at the top of Live.</Text>
                                </View>
                                <Switch
                                    accessibilityLabel="Show filter banner"
                                    value={showBanner}
                                    onValueChange={setShowBanner}
                                    trackColor={{ true: colors.switchOn, false: colors.switchOff }}
                                    thumbColor={colors.white}
                                    testID="live-filter-show-banner"
                                />
                            </View>
                        </ScrollView>
                    </GestureDetector>
                    <View style={styles.footer}>
                        {glass ? null : (
                            <Pressable44
                                onPress={close}
                                style={[styles.button, styles.cancel]}
                                pressedBackground={colors.sunken}
                            >
                                <Text style={styles.label}>Cancel</Text>
                            </Pressable44>
                        )}
                        {glass ? (
                            <GlassSurface radius={26} variant="accent" interactive style={styles.applyGlass}>
                                {applyButton}
                            </GlassSurface>
                        ) : (
                            applyButton
                        )}
                    </View>
                </>
            )}
        </BottomSheet>
    )
}

const useStyles = createStyles(({ colors }) => ({
    head: { flexDirection: 'row', alignItems: 'center', gap: 8, minHeight: 44, marginTop: 6 },
    title: { ...type.sheetTitleLarge, color: colors.ink, flex: 1 },
    centerTitle: { textAlign: 'center' },
    back: { minWidth: 36, minHeight: 44, justifyContent: 'center', alignItems: 'center', borderRadius: radii.pill },
    clear: { minHeight: 44, paddingHorizontal: 8, borderRadius: radii.pill, justifyContent: 'center' },
    clearText: { ...type.buttonSmall, color: colors.ink },
    roundAction: {
        width: 44,
        height: 44,
        alignItems: 'center',
        justifyContent: 'center',
        borderRadius: 22,
        backgroundColor: colors.surface,
    },
    actionSpacer: { width: 44 },
    disabledText: { color: colors.disabled },
    scroll: { flexGrow: 0, flexShrink: 1 },
    sections: { paddingTop: 10, paddingBottom: 4, gap: 14 },
    section: { gap: 7 },
    switchRow: { flexDirection: 'row', alignItems: 'center', gap: 12, paddingHorizontal: 2, paddingVertical: 4 },
    glassSwitchRow: { backgroundColor: colors.surface, borderRadius: radii.softCard, padding: 12 },
    switchLabel: { flex: 1, gap: 3 },
    label: { ...type.buttonSmall, color: colors.ink },
    hint: { ...type.meta, color: colors.secondary },
    group: { borderWidth: 1, borderColor: colors.hairline, borderRadius: radii.card, overflow: 'hidden' },
    glassGroup: { backgroundColor: colors.surface, borderRadius: radii.softCard },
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
    activeValue: { color: colors.blue },
    footer: { flexDirection: 'row', gap: 10, paddingTop: 16 },
    button: { minHeight: 46, borderRadius: radii.pill, alignItems: 'center', justifyContent: 'center' },
    cancel: { flex: 1, borderWidth: 1, borderColor: colors.border },
    apply: { flex: 2, backgroundColor: colors.ink },
    applyText: { ...type.button, color: colors.onInk },
    applyGlass: { flex: 1 },
    applyGlassButton: { minHeight: 52, paddingHorizontal: 12, paddingVertical: 6 },
    applyGlassText: { color: colors.onAccent },
}))
