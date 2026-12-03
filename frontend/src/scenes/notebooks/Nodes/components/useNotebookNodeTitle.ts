import { useActions, useValues } from 'kea'
import posthog from 'posthog-js'
import { KeyboardEvent, useEffect, useRef, useState } from 'react'

import type { NotebookComponentToolbarTitleStatus } from 'lib/components/MarkdownNotebook/componentToolbarExtras'
import { notebookLogic } from 'scenes/notebooks/Notebook/notebookLogic'

import { isHogQLQuery } from '~/queries/schema/node-guards'

import { NotebookNodeType } from '../../types'
import { notebookNodeLogic } from '../notebookNodeLogic'

export const getCellLabel = (nodeIndex: number | undefined): string | null => {
    if (!nodeIndex) {
        return null
    }
    return `SQL ${nodeIndex}`
}

export type NotebookNodeTitleState = {
    mode: 'readonly' | 'display' | 'editing'
    isTaskCreate: boolean
    title: string
    titlePlaceholder: string
    titleStatus: NotebookComponentToolbarTitleStatus | null
    onTitleStatusClick: ((event: { stopPropagation: () => void }) => void) | undefined
    cellLabel: string | null
    customTitle: string | undefined
    cellTitle: string
    newValue: string
    setNewValue: (value: string) => void
    commitEdit: () => void
    onKeyUp: (e: KeyboardEvent<HTMLInputElement>) => void
    startEditing: () => void
}

/** State and handlers shared by the Lemon and quill node titles. */
export function useNotebookNodeTitle(): NotebookNodeTitleState {
    const { isEditable, sqlNodeIndices } = useValues(notebookLogic)
    const { editableTitle, nodeAttributes, title, titlePlaceholder, titleStatus, isEditingTitle, nodeType } =
        useValues(notebookNodeLogic)
    const { updateAttributes, toggleEditingTitle } = useActions(notebookNodeLogic)
    const [newValue, setNewValue] = useState('')
    const initialValueRef = useRef('')

    const isSqlNode =
        nodeType === NotebookNodeType.Query &&
        (isHogQLQuery(nodeAttributes.query) ||
            (nodeAttributes.query.source && isHogQLQuery(nodeAttributes.query.source)))

    const nodeIndex = isSqlNode ? sqlNodeIndices.get(nodeAttributes.nodeId) : undefined
    const cellLabel = getCellLabel(nodeIndex)
    const customTitle: string | undefined = nodeAttributes.title
    const cellTitle = cellLabel ? (customTitle ? `${cellLabel} • ${customTitle}` : cellLabel) : title

    useEffect(() => {
        const prefill = cellLabel ? (nodeAttributes.title ?? '') : nodeAttributes.title || title || ''
        setNewValue(prefill)
        initialValueRef.current = prefill
    }, [isEditingTitle]) // oxlint-disable-line react-hooks/exhaustive-deps

    const commitEdit = (): void => {
        if (newValue !== initialValueRef.current) {
            updateAttributes({ title: newValue || undefined })
            posthog.capture('notebook node title updated')
        }
        toggleEditingTitle(false)
    }

    const onKeyUp = (e: KeyboardEvent<HTMLInputElement>): void => {
        // Esc cancels, enter commits
        if (e.key === 'Escape') {
            toggleEditingTitle(false)
        } else if (e.key === 'Enter') {
            commitEdit()
        }
    }

    const startEditing = (): void => {
        toggleEditingTitle(true)
        posthog.capture('notebook editing node title')
    }

    const onTitleStatusClick =
        titleStatus && !titleStatus.loading && titleStatus.onClick
            ? (event: { stopPropagation: () => void }) => {
                  event.stopPropagation()
                  titleStatus.onClick?.()
              }
            : undefined

    return {
        mode: !isEditable || editableTitle === false ? 'readonly' : !isEditingTitle ? 'display' : 'editing',
        isTaskCreate: nodeType === NotebookNodeType.TaskCreate,
        title,
        titlePlaceholder,
        titleStatus,
        onTitleStatusClick,
        cellLabel,
        customTitle,
        cellTitle,
        newValue,
        setNewValue,
        commitEdit,
        onKeyUp,
        startEditing,
    }
}
