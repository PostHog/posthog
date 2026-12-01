import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { IconPlus } from '@posthog/icons'
import { Button, Input } from '@posthog/quill'

import { aeoKeywordsCreateBodyKeywordsItemMax } from 'products/web_analytics/frontend/generated/api.zod'

import { aiVisibilitySetupReviewLogic } from './aiVisibilitySetupReviewLogic'
import { keywordLines } from './keywordsReport'

/** Adds the person's own keywords to the ones setup picked. */
export const AiVisibilitySetupKeywordAddForm = (): JSX.Element => {
    const { keywordRows } = useValues(aiVisibilitySetupReviewLogic)
    const { addKeywords } = useActions(aiVisibilitySetupReviewLogic)
    const [text, setText] = useState('')
    const typed = keywordLines(text)
    const known = new Set(keywordRows.map(({ keyword }) => keyword))
    const disabledReason =
        typed.length === 0
            ? 'Type a keyword'
            : typed.every((keyword) => known.has(keyword))
              ? 'Already in the list'
              : undefined
    const submit = (): void => {
        if (!disabledReason) {
            addKeywords(text)
            setText('')
        }
    }

    return (
        <form
            className="flex items-center gap-2"
            onSubmit={(event) => {
                event.preventDefault()
                submit()
            }}
        >
            <Input
                className="max-w-80"
                size="sm"
                value={text}
                onChange={(event) => setText(event.target.value)}
                maxLength={aeoKeywordsCreateBodyKeywordsItemMax}
                placeholder="Add a keyword"
                aria-label="Keyword to add"
                data-attr="ai-visibility-setup-review-keyword-input"
            />
            <Button
                type="submit"
                variant="outline"
                disabledReason={disabledReason}
                data-attr="ai-visibility-setup-review-keyword-add"
            >
                <IconPlus />
                Add
            </Button>
        </form>
    )
}
