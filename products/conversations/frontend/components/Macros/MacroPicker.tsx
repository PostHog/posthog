import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { IconDocument } from '@posthog/icons'
import { LemonButton, LemonInput, LemonMenu, Link } from '@posthog/lemon-ui'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { urls } from 'scenes/urls'

import type { TicketMacroApi } from 'products/conversations/frontend/generated/api.schemas'

import { QuillMacroPicker } from './QuillMacroPicker'
import { macroPreview, matchMacros } from './renderMacro'
import { supportMacrosLogic } from './supportMacrosLogic'

export interface MacroPickerProps {
    disabledReason?: string | JSX.Element
    onInsert: (macro: TicketMacroApi) => void
}

export function MacroPicker({ disabledReason, onInsert }: MacroPickerProps): JSX.Element {
    const { macrosSorted, macrosLoading, macrosLoadFailed } = useValues(supportMacrosLogic)
    const { ensureMacrosLoaded } = useActions(supportMacrosLogic)
    const [query, setQuery] = useState('')
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const matches = matchMacros(macrosSorted, query)

    if (todayRailNav) {
        return <QuillMacroPicker disabledReason={disabledReason} onInsert={onInsert} />
    }

    return (
        <LemonMenu
            placement="top-start"
            closeOnClickInside
            focusBasedKeyboardNavigation={false}
            onVisibilityChange={(visible) => {
                if (visible) {
                    ensureMacrosLoaded()
                } else {
                    setQuery('')
                }
            }}
            items={[
                {
                    label: () => (
                        <LemonInput
                            autoFocus
                            fullWidth
                            size="small"
                            placeholder="Search macros"
                            value={query}
                            onChange={setQuery}
                            onClick={(event) => event.stopPropagation()}
                        />
                    ),
                },
                ...matches.map((macro) => ({
                    key: macro.id,
                    label: (
                        <span className="flex min-w-0 flex-col items-start">
                            <span className="flex max-w-full items-center gap-2">
                                <span className="truncate">{macro.name}</span>
                                {macro.shortcut ? (
                                    <span className="shrink-0 text-xs text-muted">/{macro.shortcut}</span>
                                ) : null}
                                {macro.visibility === 'personal' ? (
                                    <span className="shrink-0 text-xs text-muted">Only you</span>
                                ) : null}
                            </span>
                            <span className="max-w-full truncate text-xs text-muted">{macroPreview(macro.body)}</span>
                        </span>
                    ),
                    onClick: () => onInsert(macro),
                    'data-attr': 'support-macro-insert',
                })),
                matches.length === 0
                    ? {
                          label: () => (
                              <span className="block px-2 py-1 text-sm text-muted">
                                  {macrosLoading ? (
                                      'Loading macros'
                                  ) : macrosLoadFailed ? (
                                      <>
                                          Couldn't load macros.{' '}
                                          <Link
                                              onClick={(event) => {
                                                  event.stopPropagation()
                                                  ensureMacrosLoaded()
                                              }}
                                          >
                                              Try again
                                          </Link>
                                      </>
                                  ) : macrosSorted.length === 0 ? (
                                      <>
                                          No macros yet. Create one in{' '}
                                          <Link to={urls.settings('environment-conversations', 'conversations-macros')}>
                                              Support settings
                                          </Link>
                                          .
                                      </>
                                  ) : (
                                      'No macros match.'
                                  )}
                              </span>
                          ),
                      }
                    : null,
                {
                    label: () => (
                        <Link
                            to={urls.settings('environment-conversations', 'conversations-macros')}
                            className="block px-2 py-1 text-sm"
                        >
                            Manage macros
                        </Link>
                    ),
                },
            ]}
        >
            <LemonButton
                type="secondary"
                size="small"
                icon={<IconDocument />}
                disabledReason={disabledReason}
                data-attr="support-macro-picker"
            >
                Macros
            </LemonButton>
        </LemonMenu>
    )
}
