import { useActions, useValues } from 'kea'
import { useLayoutEffect, useMemo, useState } from 'react'

import { IconCollapse, IconExpand } from '@posthog/icons'
import { Button, cn } from '@posthog/quill'

import { releaseStageProductForScene } from 'lib/components/ReleaseStageTag/releaseStage'
import { ReleaseStageTag } from 'lib/components/ReleaseStageTag/ReleaseStageTag'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { organizationLogic } from 'scenes/organizationLogic'
import { sceneLogic } from 'scenes/sceneLogic'

import { breadcrumbsLogic } from '~/layout/navigation/Breadcrumbs/breadcrumbsLogic'
import { todayShellLogic } from '~/layout/today/todayShellLogic'
import { TodaySidebarBreadcrumb } from '~/layout/today/TodaySidebarBreadcrumb'

import { sceneLayoutLogic } from '../sceneLayoutLogic'
import { QuillSceneCrumbMenu } from './QuillSceneCrumbMenu'
import { QuillSceneHeader } from './QuillSceneHeader'
import { QuillSceneName } from './QuillSceneName'
import { QuillScenePageDescriptor } from './QuillScenePageDescriptor'
import { QuillSceneTitleActions } from './QuillSceneTitleActions'
import { QuillSceneTrail } from './QuillSceneTrail'
import { SceneDescription } from './SceneDescription'
import { useRegisterSceneMenuBarSlot, useSceneMenuBarSlotFilled } from './SceneMenuBarSlotProvider'
import { sceneProductGroups } from './sceneProductPlaces'
import { sceneResourceIcon } from './sceneResourceIcon'
import type { SceneMainTitleProps } from './SceneTitleSection'
import { SceneTitleSettingsButton } from './SceneTitleSettingsButton'
import { useSceneHeaderFit } from './useSceneHeaderFit'
import { useSceneNameEditing } from './useSceneNameEditing'

export function QuillSceneTitleSection({
    name,
    nameCopyable,
    nameSuffix,
    nameAction,
    description,
    resourceType,
    markdown = false,
    isLoading = false,
    onNameChange,
    nameError,
    onDescriptionChange,
    canEdit = false,
    forceEdit = false,
    descriptionAlwaysVisible = false,
    descriptionIgnoresForceEdit = false,
    renameDebounceMs,
    saveOnBlur = false,
    noPadding = false,
    actions,
    forceBackTo,
    scope,
    className,
    onGenerateMetadata,
    isGeneratingMetadata,
    descriptionMaxLength,
    sceneId,
    subheader,
    nameSwitcher,
}: SceneMainTitleProps): JSX.Element {
    const consistentHeader = !!useFeatureFlag('CONSISTENT_SCENE_HEADER')
    const { featureFlags } = useValues(featureFlagLogic)
    const { isAdminOrOwner } = useValues(organizationLogic)
    const productGroups = useMemo(
        () => (consistentHeader ? sceneProductGroups(featureFlags, !!isAdminOrOwner) : []),
        [consistentHeader, featureFlags, isAdminOrOwner]
    )
    const productKeyByName = useMemo(
        () => new Map(productGroups.flatMap((group) => group.items.map((item) => [item.name, item.key]))),
        [productGroups]
    )
    const { breadcrumbs } = useValues(breadcrumbsLogic)
    const { activeSceneId } = useValues(sceneLogic)
    const { showDescription } = useValues(sceneLayoutLogic)
    const { toggleShowDescription } = useActions(sceneLayoutLogic)
    const { phoneHeaderShown, sidebarBreadcrumbShown } = useValues(todayShellLogic)
    // The phone header shows the title, so this row keeps only the actions. A new resource keeps its name field.
    const titleInPhoneHeader = phoneHeaderShown && !forceEdit
    const releaseStageSceneId = sceneId ?? activeSceneId
    const releaseStageProduct = useMemo(
        () => releaseStageProductForScene(releaseStageSceneId, name),
        [releaseStageSceneId, name]
    )
    const staticName = name !== null && !titleInPhoneHeader && !(onNameChange && canEdit) && !forceEdit && !isLoading
    const nameField = name !== null && !titleInPhoneHeader && !staticName
    const descriptionForceEdit = forceEdit && !descriptionIgnoresForceEdit
    const hasDescription = description != null && (description || canEdit)
    // The two-row header shows the description on its second line, so the block under the header is left for a new
    // object's description field.
    const descriptionShown =
        hasDescription &&
        (consistentHeader
            ? descriptionForceEdit
            : descriptionAlwaysVisible ||
              (showDescription && !titleInPhoneHeader && !staticName) ||
              descriptionForceEdit)
    const descriptionToggle = !consistentHeader && hasDescription && !descriptionAlwaysVisible && (
        <Button
            variant="default"
            size="icon-sm"
            aria-label={showDescription ? 'Hide description' : 'Show description'}
            onClick={toggleShowDescription}
            data-attr={showDescription ? 'toggle-description-button-collapse' : 'toggle-description-button-expand'}
        >
            {showDescription || descriptionForceEdit ? <IconCollapse /> : <IconExpand />}
        </Button>
    )
    const backTo = forceBackTo || (breadcrumbs.length > 2 ? breadcrumbs[breadcrumbs.length - 2] : undefined)
    const backPath = !titleInPhoneHeader && backTo && 'path' in backTo ? backTo.path : undefined
    const resourceIcon = name !== null && !titleInPhoneHeader ? sceneResourceIcon(resourceType) : undefined
    const nameSuffixes = (
        // Lemon tags read --success and --warning, which quill redefines as pale fills
        <span data-not-quill className="contents">
            {releaseStageProduct && <ReleaseStageTag product={releaseStageProduct} />}
            {nameSuffix}
        </span>
    )
    const [menuBarSlot, setMenuBarSlot] = useState<HTMLDivElement | null>(null)
    useRegisterSceneMenuBarSlot(menuBarSlot)
    const fit = useSceneHeaderFit(consistentHeader && !titleInPhoneHeader ? menuBarSlot : null)
    // The menu bar's Help menu carries the settings link, so the title shows its own only without a bar.
    const menuBarShown = useSceneMenuBarSlotFilled()
    // The page-level descriptor is an object's own description. It takes a second line when there is text to show, and
    // always for people who can edit it, where an empty one reads "Add a description". So the header's height depends
    // on access, not on whether a description exists, and adding one moves nothing. A scene passes
    // `onDescriptionChange` only when its object has a description field, to viewers too, so a product page's fixed
    // summary never shows here. It edits in place like the name, with the name's editing behavior. The state lives here
    // so the line stays open while someone clears the text to retype it.
    const descriptorEditing = useSceneNameEditing({
        name: description ?? undefined,
        isLoading,
        onChange: onDescriptionChange,
        renameDebounceMs,
        saveOnBlur,
        isGeneratingMetadata,
    })
    const pageDescriptorShown =
        consistentHeader &&
        !titleInPhoneHeader &&
        !forceEdit &&
        !isLoading &&
        !!onDescriptionChange &&
        (!!description?.trim() || descriptorEditing.isEditing || canEdit)
    const { setSceneHeaderTwoLines } = useActions(sceneLayoutLogic)
    // A layout effect, so the sidebar pane header changes height in the same frame as this header.
    useLayoutEffect(() => {
        setSceneHeaderTwoLines(pageDescriptorShown)
        return () => setSceneHeaderTwoLines(false)
    }, [pageDescriptorShown, setSceneHeaderTwoLines])

    return (
        <>
            <QuillSceneHeader
                fit={fit}
                noWrap={consistentHeader}
                twoLines={pageDescriptorShown}
                summary={
                    pageDescriptorShown && (
                        <QuillScenePageDescriptor
                            description={description ?? ''}
                            markdown={markdown}
                            canEdit={canEdit}
                            onChange={onDescriptionChange}
                            editing={descriptorEditing}
                            renameDebounceMs={renameDebounceMs}
                            saveOnBlur={saveOnBlur}
                            maxLength={descriptionMaxLength}
                            isGeneratingMetadata={isGeneratingMetadata}
                        />
                    )
                }
                // A name nobody can rename sits in the trail, before this column. The column keeps its menus whole, so
                // that name truncates instead of the menus being squeezed out.
                titleClassName={consistentHeader && staticName ? 'flex-[1_0_auto]' : undefined}
                className={cn(
                    'z-30 bg-[var(--scene-layout-background)] @2xl/main-content:sticky -top-[calc(var(--spacing)*4)]',
                    !noPadding && '-mx-4',
                    titleInPhoneHeader && 'hidden has-[>div>*]:flex',
                    // A long name tops out at 240px. When the row runs out of room, the name shortens to 140px and then
                    // `useSceneHeaderFit` folds the rest of the row. The rename field sizes to its text inside the same 140px to
                    // 240px slot, so editing never pushes the menus further than the name itself would.
                    consistentHeader &&
                        '[&_div[data-attr=scene-name]>h1]:max-w-60 [&_h1[data-attr=scene-name]]:max-w-60 [&_[data-attr=scene-name]_h1]:font-medium [&_[data-attr=scene-name-edit]]:font-medium [&_h1[data-attr=scene-name]]:font-medium [&_[data-attr=scene-name-edit-row]]:flex-none [&_[data-attr=scene-title-textarea]]:w-auto [&_[data-attr=scene-title-textarea]]:max-w-60 [&_[data-attr=scene-title-textarea]]:min-w-35 [&_[data-attr=scene-title-textarea]]:flex-none [&_[data-attr=scene-title-textarea]]:font-medium [&_[data-attr=scene-title-textarea]]:[field-sizing:content]',
                    // Row 1 keeps a divider of its own only where it sticks, because row 2 scrolls under it there. In a scene
                    // too narrow to stick, the header has one divider, under row 2.
                    consistentHeader && '@max-2xl/main-content:[&:has(+[data-scene-row2])]:border-b-transparent',
                    className,
                    // Last, so a caller's spacing cannot move the row. The sidebar toggle must sit on the same spot in
                    // every scene. The menu bar portals into the row, so callers that make room for it above need not.
                    'px-4',
                    !noPadding && '-mt-4'
                )}
                // The consistent header keeps a static name's menus whole with `titleClassName` instead.
                rigidTitle={!consistentHeader && !nameField}
                back={
                    <QuillSceneTrail
                        lead={sidebarBreadcrumbShown && <TodaySidebarBreadcrumb />}
                        parent={
                            backTo && backPath
                                ? { name: backTo.name, path: backPath }
                                : scope && !titleInPhoneHeader
                                  ? { name: scope }
                                  : undefined
                        }
                        icon={resourceIcon}
                        iconLeadsName={resourceType.iconLeadsName}
                        current={
                            staticName
                                ? {
                                      name,
                                      description: consistentHeader ? undefined : description || undefined,
                                      copyable: nameCopyable,
                                  }
                                : undefined
                        }
                        keepCrumbText={consistentHeader}
                        parentMenu={
                            consistentHeader && backPath ? (
                                <QuillSceneCrumbMenu label="Products" groups={productGroups} currentKey={backPath} />
                            ) : undefined
                        }
                        currentMenu={
                            !consistentHeader ? undefined : backPath ? (
                                nameSwitcher && <QuillSceneCrumbMenu {...nameSwitcher} />
                            ) : (
                                <QuillSceneCrumbMenu
                                    label="Products"
                                    groups={productGroups}
                                    currentKey={typeof name === 'string' ? productKeyByName.get(name) : undefined}
                                />
                            )
                        }
                    />
                }
                title={
                    <>
                        {staticName && (
                            <>
                                {nameAction}
                                {nameSuffixes}
                            </>
                        )}
                        {nameField && (
                            <QuillSceneName
                                name={name}
                                isLoading={isLoading}
                                onChange={onNameChange}
                                error={nameError}
                                canEdit={canEdit}
                                forceEdit={forceEdit}
                                renameDebounceMs={renameDebounceMs}
                                saveOnBlur={saveOnBlur}
                                onGenerateMetadata={onGenerateMetadata}
                                isGeneratingMetadata={isGeneratingMetadata}
                                fieldSuffix={descriptionIgnoresForceEdit && descriptionToggle}
                                suffix={
                                    consistentHeader ? (
                                        <>
                                            {nameSwitcher && <QuillSceneCrumbMenu {...nameSwitcher} />}
                                            {nameAction}
                                            {nameSuffixes}
                                        </>
                                    ) : (
                                        <>
                                            {nameAction}
                                            {nameSuffixes}
                                            {descriptionToggle}
                                        </>
                                    )
                                }
                            />
                        )}
                        {/* The scene menu bar portals in here, so its menus follow the name after a short divider. A narrow scene wraps
                            the menus onto their own line, where the divider would lead the line, so it hides there. */}
                        <div
                            ref={setMenuBarSlot}
                            className={cn(
                                'flex shrink-0 items-center empty:hidden',
                                consistentHeader
                                    ? 'ms-1'
                                    : "before:mx-1 before:h-4 before:w-px before:shrink-0 before:bg-[var(--border)] before:content-[''] @max-xl/main-content:before:hidden"
                            )}
                        />
                    </>
                }
                actions={
                    consistentHeader ? (
                        <QuillSceneTitleActions settings={<SceneTitleSettingsButton />}>
                            {actions}
                        </QuillSceneTitleActions>
                    ) : (
                        <>
                            {actions}
                            {!menuBarShown && <SceneTitleSettingsButton />}
                        </>
                    )
                }
            />
            {consistentHeader && subheader}
            {descriptionShown && (
                <div className={cn(noPadding && cn('pl-4 pr-2', className))}>
                    <SceneDescription
                        description={description}
                        markdown={markdown}
                        isLoading={isLoading}
                        onChange={onDescriptionChange}
                        canEdit={canEdit}
                        forceEdit={descriptionForceEdit}
                        renameDebounceMs={renameDebounceMs}
                        saveOnBlur={saveOnBlur}
                        maxLength={descriptionMaxLength}
                        isGeneratingMetadata={isGeneratingMetadata}
                    />
                </div>
            )}
        </>
    )
}
