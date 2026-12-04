import './TileEditor.css'

import { type RefObject, Suspense, useState } from 'react'

import { IconX } from '@posthog/icons'
import {
    Button,
    Drawer,
    DrawerBody,
    DrawerClose,
    DrawerContent,
    DrawerDescription,
    DrawerHeader,
    DrawerPortal,
    DrawerTitle,
    Spinner,
} from '@posthog/quill'

import { useDashboard } from '../dashboard/core/dashboardContext'
import { contentTilesInOrder } from '../dashboard/document/tileTree'
import { AppearanceScope } from '../panels/core/appearance'
import { ErrorBoundary, PANEL_ERROR_TAG } from '../panels/core/ErrorBoundary'
import { findPanel } from '../panels/core/panelSpec'
import { PanelCrashed } from '../panels/core/PanelView'
import { TileEditorPreview } from './TileEditorPreview'

/** The panel beside the dashboard where a person edits one tile, with the controls its panel type supplies. */
export function TileEditor({ dashboardRef }: { dashboardRef: RefObject<HTMLElement | null> }): JSX.Element {
    const { activeTab, panels, editingTileId, showEditor, onEdit } = useDashboard()
    const editing = contentTilesInOrder(activeTab.tiles).find((tile) => tile.id === editingTileId)
    // The last tile stays while the panel slides out, so the panel does not empty first.
    const [shown, setShown] = useState(editing)
    if (editing && (editing.id !== shown?.id || editing.panel !== shown.panel)) {
        setShown(editing)
    }
    const Editor = shown && findPanel(panels, shown.panel.type)?.Editor
    const open = !!editing && !!Editor

    return (
        <Drawer swipeDirection="right" open={open} onOpenChange={(next) => !next && showEditor(null)}>
            <DrawerContent className="TileEditor" data-attr="dashboard-v2-tile-editor">
                <DrawerHeader className="TileEditor__header">
                    <DrawerTitle>Edit tile</DrawerTitle>
                    {shown?.panel.title && (
                        <DrawerDescription className="TileEditor__tile-title">{shown.panel.title}</DrawerDescription>
                    )}
                    <DrawerClose
                        data-attr="dashboard-v2-tile-editor-close"
                        render={<Button size="icon-sm" aria-label="Close" className="absolute top-3 end-3" />}
                    >
                        <IconX />
                    </DrawerClose>
                </DrawerHeader>
                <DrawerBody>
                    {shown &&
                        Editor && (
                            // The drawer's swipe takes a press on a control that is not a button, such as a switch, so it never clicks.
                            <div className="TileEditor__content" data-base-ui-swipe-ignore>
                                <ErrorBoundary resetKey={shown.panel} tag={PANEL_ERROR_TAG} fallback={<PanelCrashed />}>
                                    <Suspense
                                        fallback={
                                            <div className="TileEditor__loading">
                                                <Spinner aria-label="Loading" />
                                            </div>
                                        }
                                    >
                                        <AppearanceScope themeId={shown.sectionThemeId}>
                                            <AppearanceScope themeId={shown.panel.appearance?.colorTheme}>
                                                <Editor
                                                    panel={shown.panel}
                                                    setConfig={(config) =>
                                                        onEdit({ edit: 'setPanelConfig', id: shown.id, config })
                                                    }
                                                />
                                            </AppearanceScope>
                                        </AppearanceScope>
                                    </Suspense>
                                </ErrorBoundary>
                            </div>
                        )}
                </DrawerBody>
            </DrawerContent>
            {shown && (
                <DrawerPortal>
                    <TileEditorPreview
                        tileId={shown.id}
                        panel={shown.panel}
                        panels={panels}
                        sectionThemeId={shown.sectionThemeId}
                        open={open}
                        dashboardRef={dashboardRef}
                    />
                </DrawerPortal>
            )}
        </Drawer>
    )
}
