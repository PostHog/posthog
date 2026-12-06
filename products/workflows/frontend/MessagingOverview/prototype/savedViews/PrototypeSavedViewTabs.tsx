// PROTOTYPE (throwaway): the saved view row of a prototype table, with Reset, Save as new view, Update view and a
// menu to rename or delete a custom view. Views are saved in this browser.
import { IconEllipsis } from '@posthog/icons'
import { LemonButton, LemonMenu } from '@posthog/lemon-ui'

import { openDeleteSavedViewDialog, openSavedViewDialog } from './openSavedViewDialog'
import { SavedViewTabsRow } from './SavedViewTabsRow'
import { PrototypeSavedViews } from './usePrototypeSavedViews'

export function PrototypeSavedViewTabs({
    saved,
    viewCounts,
    dataAttr,
}: {
    saved: PrototypeSavedViews
    viewCounts: Record<string, number>
    dataAttr: string
}): JSX.Element {
    const { activeView, isModified, changes } = saved
    const custom = !activeView.builtIn
    return (
        <div className="@container/view-tabs flex min-w-0 flex-wrap items-end gap-x-3 border-b">
            <div className="min-w-0 flex-1 [&_.LemonTabs__bar]:border-b-0">
                <SavedViewTabsRow
                    views={saved.views}
                    activeViewId={activeView.id}
                    viewCounts={viewCounts}
                    isModified={isModified}
                    activeViewChanges={changes}
                    onApplyView={saved.applyView}
                    max={7}
                    dataAttr={dataAttr}
                />
            </div>
            <div className="flex shrink-0 flex-wrap items-center gap-1 pb-2" data-attr={`${dataAttr}-actions`}>
                {isModified && (
                    <>
                        <LemonButton
                            size="small"
                            type="tertiary"
                            onClick={() => saved.applyView(activeView)}
                            tooltip={`Discard your changes and go back to ${activeView.name}`}
                            data-attr={`${dataAttr}-reset`}
                        >
                            Reset
                        </LemonButton>
                        <LemonButton
                            size="small"
                            type={custom ? 'secondary' : 'primary'}
                            onClick={() => openSavedViewDialog(async (name) => saved.saveAs(name))}
                            tooltip={
                                custom
                                    ? `Keep ${activeView.name} as it was and save your changes as a new view`
                                    : `${activeView.name} is built in. Save your changes (${changes.join(', ')}) as a new view.`
                            }
                            data-attr={`${dataAttr}-save-as`}
                        >
                            Save as new view
                        </LemonButton>
                        {custom && (
                            <LemonButton
                                size="small"
                                type="primary"
                                onClick={saved.update}
                                tooltip={`Update ${activeView.name}. Changed: ${changes.join(', ')}.`}
                                data-attr={`${dataAttr}-update`}
                            >
                                Update view
                            </LemonButton>
                        )}
                    </>
                )}
                {custom && (
                    <LemonMenu
                        placement="bottom-end"
                        items={[
                            {
                                label: 'Rename view',
                                onClick: () => openSavedViewDialog(async (name) => saved.rename(name), activeView.name),
                            },
                            {
                                label: 'Delete view',
                                status: 'danger',
                                onClick: () => openDeleteSavedViewDialog(activeView.name, async () => saved.remove()),
                            },
                        ]}
                    >
                        <LemonButton
                            size="small"
                            type="tertiary"
                            icon={<IconEllipsis />}
                            aria-label="More options"
                            data-attr={`${dataAttr}-more-options`}
                        />
                    </LemonMenu>
                )}
            </div>
        </div>
    )
}
