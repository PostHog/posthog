import { useValues } from 'kea'
import { useMemo, useState } from 'react'

import { cn } from '@posthog/quill'

import { releaseStageProductForScene } from 'lib/components/ReleaseStageTag/releaseStage'
import { ReleaseStageTag } from 'lib/components/ReleaseStageTag/ReleaseStageTag'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { organizationLogic } from 'scenes/organizationLogic'
import { sceneLogic } from 'scenes/sceneLogic'

import { breadcrumbsLogic } from '~/layout/navigation/Breadcrumbs/breadcrumbsLogic'
import { todayShellLogic } from '~/layout/today/todayShellLogic'
import { TodaySidebarBreadcrumb } from '~/layout/today/TodaySidebarBreadcrumb'

import { QuillSceneName } from './QuillSceneName'
import { SceneDescription } from './SceneDescription'
import { SceneHeader } from './sceneHeader/SceneHeader'
import { SceneHeaderCrumbMenu } from './sceneHeader/SceneHeaderCrumbMenu'
import { SceneHeaderDescription } from './sceneHeader/SceneHeaderDescription'
import { SceneHeaderTrail } from './sceneHeader/SceneHeaderTrail'
import { sceneProductGroups } from './sceneHeader/sceneProductPlaces'
import { useRegisterSceneMenuBarSlot } from './SceneMenuBarSlotProvider'
import { sceneResourceIcon } from './sceneResourceIcon'
import type { SceneMainTitleProps } from './SceneTitleSection'
import { SceneTitleSettingsButton } from './SceneTitleSettingsButton'
import { useSceneNameEditing } from './useSceneNameEditing'

/** `SceneTitleSection` under the Today layout. It maps the title section's props onto the `SceneHeader` slots. */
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
    pageCallout,
    tabs,
    tabActions,
    tabDescription,
    nameSwitcher,
}: SceneMainTitleProps): JSX.Element {
    const { featureFlags } = useValues(featureFlagLogic)
    const { isAdminOrOwner } = useValues(organizationLogic)
    const productGroups = useMemo(
        () => sceneProductGroups(featureFlags, !!isAdminOrOwner),
        [featureFlags, isAdminOrOwner]
    )
    const productKeyByName = useMemo(
        () => new Map(productGroups.flatMap((group) => group.items.map((item) => [item.name, item.key]))),
        [productGroups]
    )
    const { breadcrumbs } = useValues(breadcrumbsLogic)
    const { activeSceneId } = useValues(sceneLogic)
    const { phoneHeaderShown, sidebarBreadcrumbShown } = useValues(todayShellLogic)
    // The phone header shows the title, so this row keeps only the actions. A new resource keeps its name field.
    const titleInPhoneHeader = phoneHeaderShown && !forceEdit
    const releaseStageSceneId = sceneId ?? activeSceneId
    const releaseStageProduct = useMemo(
        () => releaseStageProductForScene(releaseStageSceneId, name),
        [releaseStageSceneId, name]
    )
    const nameShown = name !== null && !titleInPhoneHeader
    const staticName = nameShown && !(onNameChange && canEdit) && !forceEdit && !isLoading
    const nameField = nameShown && !staticName
    const descriptionForceEdit = forceEdit && !descriptionIgnoresForceEdit
    // The header shows the description on its second line, so the block under the header is only for a new object's
    // description field.
    const descriptionShown = description != null && (!!description || canEdit) && descriptionForceEdit
    const backTo = forceBackTo || (breadcrumbs.length > 2 ? breadcrumbs[breadcrumbs.length - 2] : undefined)
    const backPath = !titleInPhoneHeader && backTo && 'path' in backTo ? backTo.path : undefined
    const resourceIcon = nameShown ? sceneResourceIcon(resourceType) : undefined
    const nameSuffixes = (
        // Lemon tags read --success and --warning, which quill redefines as pale fills
        <span data-not-quill className="contents">
            {releaseStageProduct && <ReleaseStageTag product={releaseStageProduct} />}
            {nameSuffix}
        </span>
    )
    const [menuBarSlot, setMenuBarSlot] = useState<HTMLDivElement | null>(null)
    useRegisterSceneMenuBarSlot(menuBarSlot)
    // The page description is an object's own description. It takes a second line when there is text to show, and
    // always for people who can edit it, where an empty one reads "Add a description". So the header's height depends
    // on access, not on whether a description exists, and adding one moves nothing. A scene passes
    // `onDescriptionChange` only when its object has a description field, to viewers too, so a product page's fixed
    // summary never shows here. It edits in place like the name, with the name's editing behavior. The state lives here
    // so the line stays open while someone clears the text to retype it.
    const descriptionEditing = useSceneNameEditing({
        name: description ?? undefined,
        isLoading,
        onChange: onDescriptionChange,
        renameDebounceMs,
        saveOnBlur,
        isGeneratingMetadata,
    })
    const pageDescriptionShown =
        !titleInPhoneHeader &&
        !forceEdit &&
        !isLoading &&
        !!onDescriptionChange &&
        (!!description?.trim() || descriptionEditing.isEditing || canEdit)

    return (
        <>
            <SceneHeader
                menuSlotRef={setMenuBarSlot}
                className={cn(
                    !noPadding && '-mx-4',
                    titleInPhoneHeader && 'hidden has-[[data-scene-header-actions]>*]:flex',
                    className,
                    // After the scene's class, so its spacing cannot move the row off the top of the scene.
                    !noPadding && '-mt-4'
                )}
                trail={
                    <SceneHeaderTrail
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
                        current={staticName ? { name, copyable: nameCopyable } : undefined}
                        parentMenu={
                            backPath ? (
                                <SceneHeaderCrumbMenu label="Products" groups={productGroups} currentKey={backPath} />
                            ) : undefined
                        }
                        currentMenu={
                            backPath ? (
                                nameSwitcher && <SceneHeaderCrumbMenu {...nameSwitcher} />
                            ) : (
                                <SceneHeaderCrumbMenu
                                    label="Products"
                                    groups={productGroups}
                                    currentKey={typeof name === 'string' ? productKeyByName.get(name) : undefined}
                                />
                            )
                        }
                    />
                }
                name={
                    staticName ? (
                        <>
                            {nameAction}
                            {nameSuffixes}
                        </>
                    ) : nameField ? (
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
                            suffix={
                                <>
                                    {nameSwitcher && <SceneHeaderCrumbMenu {...nameSwitcher} />}
                                    {nameAction}
                                    {nameSuffixes}
                                </>
                            }
                        />
                    ) : undefined
                }
                // The settings link comes first, so a narrow scene hides it with the other secondary actions. The Help
                // menu links the same page.
                actions={
                    <>
                        <SceneTitleSettingsButton />
                        {actions}
                    </>
                }
                description={
                    pageDescriptionShown && (
                        <SceneHeaderDescription
                            description={description ?? ''}
                            markdown={markdown}
                            canEdit={canEdit}
                            onChange={onDescriptionChange}
                            editing={descriptionEditing}
                            renameDebounceMs={renameDebounceMs}
                            saveOnBlur={saveOnBlur}
                            maxLength={descriptionMaxLength}
                            isGeneratingMetadata={isGeneratingMetadata}
                        />
                    )
                }
                pageCallout={pageCallout}
                tabs={tabs}
                tabActions={tabActions}
                tabDescription={tabDescription}
            />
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
