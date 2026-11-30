import { useMountedLogic, useValues } from 'kea'

import { Button, Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@posthog/quill'

import { LemonSelect, LemonSelectOptions } from 'lib/lemon-ui/LemonSelect'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { isKeyOf } from 'lib/utils/guards'
import { objectsEqual } from 'lib/utils/objects'
import { cleanedInsightActorsQueryOptions } from 'scenes/trends/persons-modal/persons-modal-utils'

import { dataNodeLogic } from '~/queries/nodes/DataNode/dataNodeLogic'
import { insightActorsQueryOptionsLogic } from '~/queries/nodes/DataTable/insightActorsQueryOptionsLogic'
import { InsightActorsQuery } from '~/queries/schema/schema-general'

interface InsightActorsQueryOptionsProps {
    query: InsightActorsQuery
    setQuery?: (query: InsightActorsQuery) => void
}
export function InsightActorsQueryOptions({ setQuery, query }: InsightActorsQueryOptionsProps): JSX.Element | null {
    const localDataNodeLogic = useMountedLogic(dataNodeLogic)
    const { insightActorsQueryOptions } = useValues(
        insightActorsQueryOptionsLogic({
            key: localDataNodeLogic.key,
            query: query,
        })
    )
    const quillSurface = useQuillSurface()

    if (quillSurface && query && insightActorsQueryOptions) {
        // Option values can be arrays or numbers, so each option is keyed by its position.
        return (
            <>
                {cleanedInsightActorsQueryOptions(insightActorsQueryOptions, query).map(([key, rawOptions]) => {
                    // The same cast the Lemon select makes: every option kind carries a label and a value.
                    const options = rawOptions as { label: React.ReactNode; value: unknown }[]
                    const current = isKeyOf(key, query) && !Array.isArray(query[key]) ? query[key] : null
                    const selectedIndex = options.findIndex((option) => objectsEqual(option.value, current))
                    return (
                        <Select<string>
                            key={key}
                            value={selectedIndex >= 0 ? String(selectedIndex) : null}
                            onValueChange={(index) =>
                                index !== null && setQuery?.({ ...query, [key]: options[Number(index)].value })
                            }
                        >
                            <SelectTrigger render={<Button variant="outline" left className="min-w-32" />}>
                                <SelectValue placeholder={key}>
                                    {(index: string) => options[Number(index)]?.label}
                                </SelectValue>
                            </SelectTrigger>
                            <SelectContent align="start" alignItemWithTrigger={false}>
                                {options.map((option, index) => (
                                    <SelectItem key={index} value={String(index)}>
                                        {option.label}
                                    </SelectItem>
                                ))}
                            </SelectContent>
                        </Select>
                    )
                })}
            </>
        )
    }

    return query && insightActorsQueryOptions ? (
        <>
            {cleanedInsightActorsQueryOptions(insightActorsQueryOptions, query).map(([key, options]) => (
                <div key={key}>
                    <LemonSelect
                        fullWidth
                        className="min-w-32"
                        placeholder={key}
                        value={isKeyOf(key, query) && !Array.isArray(query[key]) ? query[key] : null}
                        onChange={(v) =>
                            setQuery?.({
                                ...query,
                                [key]: v,
                            })
                        }
                        options={options as LemonSelectOptions<any>}
                    />
                </div>
            ))}
        </>
    ) : null
}
