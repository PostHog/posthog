import { useValues } from 'kea'

import { IconChevronDown } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'
import {
    Button,
    ButtonGroup,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
} from '@posthog/quill'

import { IconTableChart } from 'lib/lemon-ui/icons'
import { LemonMenuOverlay } from 'lib/lemon-ui/LemonMenu/LemonMenu'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { urls } from 'scenes/urls'

import { DataTableNode } from '~/queries/schema/schema-general'

import { dataTableLogic } from './dataTableLogic'

interface DataTableOpenEditorProps {
    query: DataTableNode
    setQuery?: (query: DataTableNode) => void
}

export function DataTableOpenEditor({ query }: DataTableOpenEditorProps): JSX.Element | null {
    const { response } = useValues(dataTableLogic)
    const quillSurface = useQuillSurface()
    const hogql = response && 'hogql' in response && response.hogql ? response.hogql : null

    if (quillSurface) {
        const openAsInsight = (
            <Button
                variant="outline"
                nativeButton={false}
                render={<LinkPrimitive to={urls.insightNew({ query })} />}
                data-attr="open-json-editor-button"
            >
                <IconTableChart />
                Open as new insight
            </Button>
        )
        if (!hogql) {
            return openAsInsight
        }
        return (
            <ButtonGroup>
                {openAsInsight}
                <DropdownMenu>
                    <DropdownMenuTrigger
                        render={<Button variant="outline" size="icon" aria-label="More ways to open this query" />}
                    >
                        <IconChevronDown />
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end">
                        <DropdownMenuItem
                            render={<LinkPrimitive to={urls.sqlEditor({ query: hogql })} />}
                            data-attr="open-sql-editor-button"
                        >
                            Open in SQL editor
                        </DropdownMenuItem>
                    </DropdownMenuContent>
                </DropdownMenu>
            </ButtonGroup>
        )
    }

    return (
        <LemonButton
            type="secondary"
            icon={<IconTableChart />}
            to={urls.insightNew({ query })}
            sideAction={
                hogql
                    ? {
                          dropdown: {
                              overlay: (
                                  <LemonMenuOverlay
                                      items={[
                                          {
                                              label: 'Open in SQL editor',
                                              to: urls.sqlEditor({ query: hogql }),
                                              'data-attr': 'open-sql-editor-button',
                                          },
                                      ]}
                                  />
                              ),
                          },
                      }
                    : undefined
            }
            data-attr="open-json-editor-button"
            size="small"
        >
            Open as new insight
        </LemonButton>
    )
}
