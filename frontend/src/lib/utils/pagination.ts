interface PaginatedPage<T> {
    results: T[]
    next?: string | null
}

export async function loadAllPages<T>(loadPage: (offset: number) => Promise<PaginatedPage<T>>): Promise<T[]> {
    const results: T[] = []
    let page: PaginatedPage<T>
    do {
        page = await loadPage(results.length)
        results.push(...page.results)
    } while (page.next && page.results.length > 0)
    return results
}
