import { useEffect, useState } from 'react'

export type MarkdownNotebookEntityListPickerItem = {
    id: string | number
    name: string
    description?: string | null
}

/** Loads the pickable entities each time the picker opens and filters them by the typed search, client-side. */
export function useEntityListPickerItems(
    isOpen: boolean,
    loadItems: () => Promise<MarkdownNotebookEntityListPickerItem[]>
): {
    search: string
    setSearch: (search: string) => void
    filteredItems: MarkdownNotebookEntityListPickerItem[]
    isLoading: boolean
} {
    const [search, setSearch] = useState('')
    const [items, setItems] = useState<MarkdownNotebookEntityListPickerItem[]>([])
    const [isLoading, setIsLoading] = useState(false)

    useEffect(() => {
        if (!isOpen) {
            setSearch('')
            return
        }

        let cancelled = false
        setIsLoading(true)
        loadItems()
            .then((loadedItems) => {
                if (!cancelled) {
                    setItems(loadedItems)
                }
            })
            .catch(() => {
                if (!cancelled) {
                    setItems([])
                }
            })
            .finally(() => {
                if (!cancelled) {
                    setIsLoading(false)
                }
            })
        return () => {
            cancelled = true
        }
    }, [isOpen, loadItems])

    const normalizedSearch = search.trim().toLowerCase()
    const filteredItems = normalizedSearch
        ? items.filter((item) => item.name.toLowerCase().includes(normalizedSearch))
        : items

    return { search, setSearch, filteredItems, isLoading }
}
