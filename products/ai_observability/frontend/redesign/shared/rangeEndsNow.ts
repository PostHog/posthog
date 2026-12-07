const ABSOLUTE_DATE = /^\d{4}-\d{2}-\d{2}/

export interface DateRangeParams {
    date_from?: string | null
    date_to?: string | null
}

/** Whether a range reads up to now, so reading it again later covers a later window. Only two absolute dates fix it. */
export function rangeEndsNow({ date_from, date_to }: DateRangeParams): boolean {
    return !date_to || !ABSOLUTE_DATE.test(date_to) || !date_from || !ABSOLUTE_DATE.test(date_from)
}
