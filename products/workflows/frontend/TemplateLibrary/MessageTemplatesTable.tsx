import './MessageTemplatesGrid.scss'

import { useActions, useMountedLogic, useValues } from 'kea'
import { router } from 'kea-router'

import * as readingIsMagicPng from '@posthog/brand/hoggies/png/reading-is-magic'
import { IconPlus, IconTrash } from '@posthog/icons'
import { LemonButton, LemonCheckbox } from '@posthog/lemon-ui'

import { pngHoggie } from 'lib/brand/hoggies'
import { MemberSelect } from 'lib/components/MemberSelect'
import { ProductIntroduction } from 'lib/components/ProductIntroduction/ProductIntroduction'
import { TagSelect } from 'lib/components/TagSelect'
import { TagsInputSelect } from 'lib/components/TagsInputSelect'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { More } from 'lib/lemon-ui/LemonButton/More'
import { LemonDialog } from 'lib/lemon-ui/LemonDialog'
import { LemonField } from 'lib/lemon-ui/LemonField'
import { LemonInput } from 'lib/lemon-ui/LemonInput'
import { LemonMenuOverlay } from 'lib/lemon-ui/LemonMenu/LemonMenu'
import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { Spinner } from 'lib/lemon-ui/Spinner'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import MaxTool from 'scenes/max/MaxTool'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { MessageTemplateCard } from './MessageTemplateCard'
import { messageTemplatesLogic, saveTemplateTags } from './messageTemplatesLogic'
import { newTemplateAgentLogic } from './newTemplateAgentLogic'
import { templateSectionFor, templateUrlInSection } from './templateSection'

const HedgehogReadingIsMagic = pngHoggie(readingIsMagicPng)

export function MessageTemplatesTable(): JSX.Element {
    useMountedLogic(messageTemplatesLogic)
    const {
        templates,
        templatesLoading,
        hasActiveFilters,
        canLoadMoreTemplates,
        canRetryTemplates,
        moreTemplatesLoading,
        search,
        createdByFilter,
        transactionalOnly,
        tagsFilter,
    } = useValues(messageTemplatesLogic)
    const {
        deleteTemplate,
        createTemplate,
        duplicateTemplate,
        loadMoreTemplates,
        loadTemplates,
        setSearch,
        setCreatedByFilter,
        setTransactionalOnly,
        setTagsFilter,
    } = useActions(messageTemplatesLogic)
    const transactionalEmailsEnabled = useFeatureFlag('WORKFLOWS_TRANSACTIONAL_EMAIL_API')
    const { startNewTemplate } = useActions(newTemplateAgentLogic)

    const showProductIntroduction = !templatesLoading && templates.length === 0 && !hasActiveFilters
    // Same check as the "New template" button in the header: the template API needs Editor access.
    const editTemplatesDisabledReason = getAccessControlDisabledReason(
        AccessControlResourceType.Workflow,
        AccessControlLevel.Editor
    )

    return (
        <div className="templates-section" data-attr="message-templates-table">
            {showProductIntroduction && (
                <ProductIntroduction
                    thingName="message template"
                    description="Create and manage reusable message templates for your workflows."
                    docsURL="https://posthog.com/docs/workflows"
                    action={startNewTemplate}
                    customHog={HedgehogReadingIsMagic}
                    isEmpty
                />
            )}
            <MaxTool
                identifier="create_message_template"
                context={{}}
                callback={(toolOutput: any) => {
                    createTemplate({ template: JSON.parse(toolOutput) })
                }}
            >
                <div className="relative" />
            </MaxTool>
            <div className="flex items-center gap-2 mb-4">
                <LemonInput
                    type="search"
                    placeholder="Search templates"
                    value={search}
                    onChange={setSearch}
                    data-attr="templates-search"
                />
                <div className="flex items-center gap-2">
                    <span className="text-secondary whitespace-nowrap">Created by:</span>
                    <MemberSelect
                        includeServiceAccounts
                        value={createdByFilter}
                        onChange={(user) => setCreatedByFilter(user?.id ?? null)}
                    />
                </div>
                <div className="flex items-center gap-2">
                    <span className="text-secondary whitespace-nowrap">Tags:</span>
                    <TagSelect
                        size="small"
                        defaultLabel="Any tags"
                        value={tagsFilter}
                        onChange={setTagsFilter}
                        listDataAttr="templates-tags-filter-list"
                    />
                </div>
                {transactionalEmailsEnabled && (
                    <LemonCheckbox
                        label="Transactional only"
                        checked={transactionalOnly}
                        onChange={setTransactionalOnly}
                        bordered
                        size="small"
                        data-attr="templates-transactional-only"
                    />
                )}
            </div>
            {templatesLoading && templates.length === 0 ? (
                <Spinner className="text-6xl" />
            ) : (
                <div className="MessageTemplatesGrid">
                    {!showProductIntroduction && (
                        <button
                            type="button"
                            className={
                                editTemplatesDisabledReason
                                    ? 'MessageTemplateItem cursor-not-allowed'
                                    : 'MessageTemplateItem cursor-pointer'
                            }
                            onClick={startNewTemplate}
                            disabled={!!editTemplatesDisabledReason}
                            title={editTemplatesDisabledReason ?? undefined}
                            data-attr="message-templates-new-card"
                        >
                            <div className="MessageTemplateItemInner flex flex-col items-center justify-center gap-2 rounded border border-dashed bg-surface-primary px-4 text-center text-secondary hover:text-primary">
                                <IconPlus className="text-3xl" />
                                <span className="font-semibold">New template</span>
                                {editTemplatesDisabledReason && (
                                    <span className="text-xs">{editTemplatesDisabledReason}</span>
                                )}
                            </div>
                        </button>
                    )}
                    {templates.map((template, index) => (
                        <MessageTemplateCard
                            key={template.id}
                            template={template}
                            index={index}
                            onClick={() =>
                                router.actions.push(
                                    templateUrlInSection(
                                        template.id,
                                        templateSectionFor(router.values.location.pathname)
                                    )
                                )
                            }
                            onTagClick={(tag) => !tagsFilter.includes(tag) && setTagsFilter([...tagsFilter, tag])}
                            actions={
                                <More
                                    size="small"
                                    overlay={
                                        <LemonMenuOverlay
                                            items={[
                                                {
                                                    label: 'Duplicate',
                                                    onClick: () => duplicateTemplate(template),
                                                    disabledReason: editTemplatesDisabledReason,
                                                },
                                                {
                                                    label: 'Edit tags',
                                                    disabledReason: editTemplatesDisabledReason,
                                                    onClick: () =>
                                                        LemonDialog.openForm({
                                                            title: 'Edit tags',
                                                            // A rejected save keeps the dialog open, so the
                                                            // selection survives a validation error or a retry.
                                                            shouldAwaitSubmit: true,
                                                            initialValues: { tags: [...(template.tags ?? [])] },
                                                            content: (
                                                                <LemonField name="tags">
                                                                    {({ value, onChange }) => (
                                                                        <TagsInputSelect
                                                                            value={value}
                                                                            onChange={onChange}
                                                                            placeholder='try "growth"'
                                                                            autoFocus
                                                                            data-attr="template-tags-input"
                                                                        />
                                                                    )}
                                                                </LemonField>
                                                            ),
                                                            onSubmit: async ({ tags }) => {
                                                                try {
                                                                    await saveTemplateTags(template, tags)
                                                                } catch (error: any) {
                                                                    lemonToast.error(
                                                                        `Failed to save tags: ${error?.detail || error?.message || 'Unknown error'}`
                                                                    )
                                                                    throw error
                                                                }
                                                            },
                                                        }),
                                                },
                                                {
                                                    label: 'Delete',
                                                    status: 'danger' as const,
                                                    icon: <IconTrash />,
                                                    onClick: () => deleteTemplate(template),
                                                    disabledReason: editTemplatesDisabledReason,
                                                },
                                            ]}
                                        />
                                    }
                                />
                            }
                        />
                    ))}
                </div>
            )}
            {!templatesLoading && templates.length === 0 && hasActiveFilters && (
                <p className="text-secondary mt-4" data-attr="templates-no-matches">
                    No templates match. Try another search or clear the filters.
                </p>
            )}
            {canRetryTemplates && (
                <div className="flex justify-center mt-4">
                    <LemonButton type="secondary" onClick={() => loadTemplates()} data-attr="templates-reload">
                        Reload templates
                    </LemonButton>
                </div>
            )}
            {canLoadMoreTemplates && (
                <div className="flex justify-center mt-4">
                    <LemonButton
                        type="secondary"
                        onClick={loadMoreTemplates}
                        loading={moreTemplatesLoading}
                        data-attr="templates-load-more"
                    >
                        Load more templates
                    </LemonButton>
                </div>
            )}
        </div>
    )
}
