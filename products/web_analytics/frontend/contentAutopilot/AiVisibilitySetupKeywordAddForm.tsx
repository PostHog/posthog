import { useActions, useValues } from 'kea'

import { IconPlus } from '@posthog/icons'
import { Button, Input } from '@posthog/quill'

import { aeoKeywordsCreateBodyKeywordsItemMax } from 'products/web_analytics/frontend/generated/api.zod'

import { aiVisibilitySetupReviewLogic } from './aiVisibilitySetupReviewLogic'

/** Adds the person's own keywords to the ones setup picked. */
export const AiVisibilitySetupKeywordAddForm = (): JSX.Element => {
    const { keywordDraft, newDraftKeywords, addKeywordsDisabledReason } = useValues(aiVisibilitySetupReviewLogic)
    const { setKeywordDraft, addKeywords } = useActions(aiVisibilitySetupReviewLogic)

    return (
        <form
            className="flex items-center gap-2"
            onSubmit={(event) => {
                event.preventDefault()
                if (!addKeywordsDisabledReason) {
                    addKeywords(newDraftKeywords)
                }
            }}
        >
            <Input
                className="max-w-80"
                size="sm"
                value={keywordDraft}
                onChange={(event) => setKeywordDraft(event.target.value)}
                maxLength={aeoKeywordsCreateBodyKeywordsItemMax}
                placeholder="Add a keyword"
                aria-label="Keyword to add"
                data-attr="ai-visibility-setup-review-keyword-input"
            />
            <Button
                type="submit"
                variant="outline"
                disabledReason={addKeywordsDisabledReason}
                data-attr="ai-visibility-setup-review-keyword-add"
            >
                <IconPlus />
                Add
            </Button>
        </form>
    )
}
