import { apiMutator } from '../../../../frontend/src/lib/api-orval-mutator'
/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
import type {
    AddPlaceItemsApi,
    CreatePlaceApi,
    ExcerptChoiceApi,
    ExcerptChoiceRequestApi,
    FigureMarksApi,
    HiddenPulseNumbersApi,
    HighlightsApi,
    MovePlaceItemApi,
    PatchedUpdatePlaceApi,
    PatchedUpdatePlaceItemApi,
    PlaceApi,
    PlaceIconsApi,
    PlacesApi,
    PulsePinsApi,
    RailDisplayApi,
    ReplacePlacesApi,
    ReportKeyClausesApi,
    ReportPageApi,
    SeasonalChecklistApi,
    SeasonalProgressApi,
    SetHiddenPulseNumbersApi,
    SetPlaceIconApi,
    TodayHighlightsRetrieveParams,
    TodayReportsKeyClausesRetrieveParams,
    TodayWrappedAudioRetrieveParams,
    WrappedApi,
} from './api.schemas'

// https://stackoverflow.com/questions/49579094/typescript-conditional-types-filter-out-readonly-properties-pick-only-requir/49579497#49579497
type IfEquals<X, Y, A = X, B = never> = (<T>() => T extends X ? 1 : 2) extends <T>() => T extends Y ? 1 : 2 ? A : B

type WritableKeys<T> = {
    [P in keyof T]-?: IfEquals<{ [Q in P]: T[P] }, { -readonly [Q in P]: T[P] }, P>
}[keyof T]

type UnionToIntersection<U> = (U extends any ? (k: U) => void : never) extends (k: infer I) => void ? I : never
type DistributeReadOnlyOverUnions<T> = T extends any ? NonReadonly<T> : never

type Writable<T> = Pick<T, WritableKeys<T>>
type NonReadonly<T> = [T] extends [UnionToIntersection<T>]
    ? {
          [P in keyof Writable<T>]: T[P] extends object ? NonReadonly<NonNullable<T[P]>> : T[P]
      }
    : DistributeReadOnlyOverUnions<T>

export const getTodayExcerptChoiceCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/today/excerpt_choice/`
}

/**
 * Asks the decision model which of several code excerpts shows what a finding describes. Returns null when it is unsure. 404 when the person may not use Jev.
 * @summary Pick the code excerpt a finding describes
 */
export const todayExcerptChoiceCreate = async (
    projectId: string,
    excerptChoiceRequestApi: ExcerptChoiceRequestApi,
    options?: RequestInit
): Promise<ExcerptChoiceApi> => {
    return apiMutator<ExcerptChoiceApi>(getTodayExcerptChoiceCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(excerptChoiceRequestApi),
    })
}

export const getTodayHighlightsRetrieveUrl = (projectId: string, params?: TodayHighlightsRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/today/highlights/?${stringifiedParams}`
        : `/api/projects/${projectId}/today/highlights/`
}

/**
 * The project's key metrics and up to 6 ranked items, each labeled risk or opportunity. Queries, rules and copy templates make every item; no AI is used. The highlights are computed in the background and stay fresh for 15 minutes per person, or 1 minute when a source failed. The call never waits: while they are computed, it returns `computing` with the last ready highlights of the day, so poll every 2 seconds until the status is `ready` or `failed`. 404 when the person does not have the new navigation. A scoped key needs query:read as well, because every highlight runs a query.
 * @summary Get today's highlights
 */
export const todayHighlightsRetrieve = async (
    projectId: string,
    params?: TodayHighlightsRetrieveParams,
    options?: RequestInit
): Promise<HighlightsApi> => {
    return apiMutator<HighlightsApi>(getTodayHighlightsRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getTodayPlacesRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/today/places/`
}

/**
 * The person's own navigation rail in this project, top to bottom. Each place is a tile that opens a sidebar of links and section headings, or a link tile that opens one page. Use the ids from here to change places and items. places is null until the person opens the new navigation once. 404 when the person does not have the new navigation.
 * @summary List the places on the rail
 */
export const todayPlacesRetrieve = async (projectId: string, options?: RequestInit): Promise<PlacesApi> => {
    return apiMutator<PlacesApi>(getTodayPlacesRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getTodayPlacesUpdateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/today/places/`
}

/**
 * Saves the whole rail at once, as the app does after each edit. base_version must be the version the change starts from.
 * @summary Replace the whole rail
 */
export const todayPlacesUpdate = async (
    projectId: string,
    replacePlacesApi: ReplacePlacesApi,
    options?: RequestInit
): Promise<PlacesApi> => {
    return apiMutator<PlacesApi>(getTodayPlacesUpdateUrl(projectId), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(replacePlacesApi),
    })
}

export const getTodayPlacesPartialUpdateUrl = (projectId: string, placeId: string) => {
    return `/api/projects/${projectId}/today/places/${placeId}/`
}

/**
 * PATCH renames a place, changes its icon or automatic sections, or moves it on the rail. DELETE removes it from the rail.
 * @summary Change or remove a place
 */
export const todayPlacesPartialUpdate = async (
    projectId: string,
    placeId: string,
    patchedUpdatePlaceApi?: PatchedUpdatePlaceApi,
    options?: RequestInit
): Promise<PlaceApi | void> => {
    return apiMutator<PlaceApi | void>(getTodayPlacesPartialUpdateUrl(projectId, placeId), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedUpdatePlaceApi),
    })
}

export const getTodayPlacesDestroyUrl = (projectId: string, placeId: string) => {
    return `/api/projects/${projectId}/today/places/${placeId}/`
}

/**
 * PATCH renames a place, changes its icon or automatic sections, or moves it on the rail. DELETE removes it from the rail.
 * @summary Change or remove a place
 */
export const todayPlacesDestroy = async (
    projectId: string,
    placeId: string,
    options?: RequestInit
): Promise<PlaceApi | void> => {
    return apiMutator<PlaceApi | void>(getTodayPlacesDestroyUrl(projectId, placeId), {
        ...options,
        method: 'DELETE',
    })
}

export const getTodayPlacesIconUpdateUrl = (projectId: string, placeId: string) => {
    return `/api/projects/${projectId}/today/places/${placeId}/icon/`
}

/**
 * Sets the icon of a place's tile on the rail, or of one link in its sidebar when item_id is given. Leave icon out to go back to the default icon.
 * @summary Change the icon of a place or a link
 */
export const todayPlacesIconUpdate = async (
    projectId: string,
    placeId: string,
    setPlaceIconApi?: SetPlaceIconApi,
    options?: RequestInit
): Promise<PlaceApi> => {
    return apiMutator<PlaceApi>(getTodayPlacesIconUpdateUrl(projectId, placeId), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(setPlaceIconApi),
    })
}

export const getTodayPlacesItemsCreateUrl = (projectId: string, placeId: string) => {
    return `/api/projects/${projectId}/today/places/${placeId}/items/`
}

/**
 * Adds links and section headings to a place's sidebar. A section heading groups the links after it, up to the next heading, so add a heading and then its links in one call.
 * @summary Add links and sections to a place
 */
export const todayPlacesItemsCreate = async (
    projectId: string,
    placeId: string,
    addPlaceItemsApi: AddPlaceItemsApi,
    options?: RequestInit
): Promise<PlaceApi> => {
    return apiMutator<PlaceApi>(getTodayPlacesItemsCreateUrl(projectId, placeId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(addPlaceItemsApi),
    })
}

export const getTodayPlacesItemsPartialUpdateUrl = (projectId: string, placeId: string, itemId: string) => {
    return `/api/projects/${projectId}/today/places/${placeId}/items/${itemId}/`
}

/**
 * PATCH renames a link or a section heading, or changes a link's icon. DELETE removes it from the place. Removing a heading keeps its links.
 * @summary Change or remove a link or section
 */
export const todayPlacesItemsPartialUpdate = async (
    projectId: string,
    placeId: string,
    itemId: string,
    patchedUpdatePlaceItemApi?: PatchedUpdatePlaceItemApi,
    options?: RequestInit
): Promise<PlaceApi> => {
    return apiMutator<PlaceApi>(getTodayPlacesItemsPartialUpdateUrl(projectId, placeId, itemId), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedUpdatePlaceItemApi),
    })
}

export const getTodayPlacesItemsDestroyUrl = (projectId: string, placeId: string, itemId: string) => {
    return `/api/projects/${projectId}/today/places/${placeId}/items/${itemId}/`
}

/**
 * PATCH renames a link or a section heading, or changes a link's icon. DELETE removes it from the place. Removing a heading keeps its links.
 * @summary Change or remove a link or section
 */
export const todayPlacesItemsDestroy = async (
    projectId: string,
    placeId: string,
    itemId: string,
    options?: RequestInit
): Promise<PlaceApi> => {
    return apiMutator<PlaceApi>(getTodayPlacesItemsDestroyUrl(projectId, placeId, itemId), {
        ...options,
        method: 'DELETE',
    })
}

export const getTodayPlacesItemsMoveCreateUrl = (projectId: string, placeId: string, itemId: string) => {
    return `/api/projects/${projectId}/today/places/${placeId}/items/${itemId}/move/`
}

/**
 * Reorders an item inside its place, or moves or copies it to another place. Returns the place it lands in.
 * @summary Move or copy a link or section
 */
export const todayPlacesItemsMoveCreate = async (
    projectId: string,
    placeId: string,
    itemId: string,
    movePlaceItemApi?: MovePlaceItemApi,
    options?: RequestInit
): Promise<PlaceApi> => {
    return apiMutator<PlaceApi>(getTodayPlacesItemsMoveCreateUrl(projectId, placeId, itemId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(movePlaceItemApi),
    })
}

export const getTodayPlacesCreateCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/today/places/create/`
}

/**
 * Adds a tile to the rail. Give items to fill its sidebar with links and section headings in one call. Give link instead to make a link tile, which opens one page with no sidebar.
 * @summary Create a place on the rail
 */
export const todayPlacesCreateCreate = async (
    projectId: string,
    createPlaceApi: CreatePlaceApi,
    options?: RequestInit
): Promise<PlaceApi> => {
    return apiMutator<PlaceApi>(getTodayPlacesCreateCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(createPlaceApi),
    })
}

export const getTodayPlacesDisplayUpdateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/today/places/display/`
}

/**
 * Sets whether the rail shows icons with labels, or only icons in a narrower rail.
 * @summary Show the rail with or without labels
 */
export const todayPlacesDisplayUpdate = async (
    projectId: string,
    railDisplayApi: RailDisplayApi,
    options?: RequestInit
): Promise<PlacesApi> => {
    return apiMutator<PlacesApi>(getTodayPlacesDisplayUpdateUrl(projectId), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(railDisplayApi),
    })
}

export const getTodayPlacesIconsRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/today/places/icons/`
}

/**
 * Every icon key with what it shows. Pick a key from here before you set an icon.
 * @summary List the icons a place or link can show
 */
export const todayPlacesIconsRetrieve = async (projectId: string, options?: RequestInit): Promise<PlaceIconsApi> => {
    return apiMutator<PlaceIconsApi>(getTodayPlacesIconsRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getTodayPlacesResetCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/today/places/reset/`
}

/**
 * Removes every custom place and change. The person gets the default places the next time PostHog loads.
 * @summary Reset the rail to the default places
 */
export const todayPlacesResetCreate = async (projectId: string, options?: RequestInit): Promise<PlacesApi> => {
    return apiMutator<PlacesApi>(getTodayPlacesResetCreateUrl(projectId), {
        ...options,
        method: 'POST',
    })
}

export const getTodayPulsePinsRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/today/pulse_pins/`
}

/**
 * The numbers the person keeps at the start of the key numbers on their home, in order. Suggestions fill the free places. 404 when the person does not have the new navigation.
 * @summary Get the numbers the person keeps
 */
export const todayPulsePinsRetrieve = async (projectId: string, options?: RequestInit): Promise<PulsePinsApi> => {
    return apiMutator<PulsePinsApi>(getTodayPulsePinsRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getTodayPulsePinsUpdateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/today/pulse_pins/`
}

/**
 * Replaces the numbers the person keeps at the start of the key numbers, in order. Repeated keys are dropped and only the first 4 are kept. The next highlights request computes the new numbers. 404 when the person does not have the new navigation.
 * @summary Set the numbers the person keeps
 */
export const todayPulsePinsUpdate = async (
    projectId: string,
    pulsePinsApi: NonReadonly<PulsePinsApi>,
    options?: RequestInit
): Promise<PulsePinsApi> => {
    return apiMutator<PulsePinsApi>(getTodayPulsePinsUpdateUrl(projectId), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(pulsePinsApi),
    })
}

export const getTodayPulsePinsHiddenUpdateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/today/pulse_pins/hidden/`
}

/**
 * Replaces the numbers the person hid from the key numbers. Suggestions skip them, so the next highlights request computes other numbers in their places. Repeated keys are dropped and only the last 50 are kept. 404 when the person does not have the new navigation.
 * @summary Set the numbers the person hid
 */
export const todayPulsePinsHiddenUpdate = async (
    projectId: string,
    setHiddenPulseNumbersApi: SetHiddenPulseNumbersApi,
    options?: RequestInit
): Promise<HiddenPulseNumbersApi> => {
    return apiMutator<HiddenPulseNumbersApi>(getTodayPulsePinsHiddenUpdateUrl(projectId), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(setHiddenPulseNumbersApi),
    })
}

export const getTodayReportsFigureMarksRetrieveUrl = (projectId: string, reportId: string) => {
    return `/api/projects/${projectId}/today/reports/${reportId}/figure_marks/`
}

/**
 * The numbers in the report's lead and impact sentence that a signal or the agent's research states, each with the sentence that states it. A number is marked only when the decision model is sure it is a measured result and that one source states the same result. 404 when the report is missing or the person may not use Jev.
 * @summary Mark the numbers of a report with their sources
 */
export const todayReportsFigureMarksRetrieve = async (
    projectId: string,
    reportId: string,
    options?: RequestInit
): Promise<FigureMarksApi> => {
    return apiMutator<FigureMarksApi>(getTodayReportsFigureMarksRetrieveUrl(projectId, reportId), {
        ...options,
        method: 'GET',
    })
}

export const getTodayReportsKeyClausesRetrieveUrl = (
    projectId: string,
    reportId: string,
    params?: TodayReportsKeyClausesRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/today/reports/${reportId}/key_clauses/?${stringifiedParams}`
        : `/api/projects/${projectId}/today/reports/${reportId}/key_clauses/`
}

/**
 * The clauses in the report page's lead, impact sentence and proposal that state the problem, its cause or the fix, each with sentences from the report that explain it. Only clauses the report explains further are returned, at most 2 across all texts. 404 when the report is missing or the person may not use Jev.
 * @summary Mark the key clauses of a report
 */
export const todayReportsKeyClausesRetrieve = async (
    projectId: string,
    reportId: string,
    params?: TodayReportsKeyClausesRetrieveParams,
    options?: RequestInit
): Promise<ReportKeyClausesApi> => {
    return apiMutator<ReportKeyClausesApi>(getTodayReportsKeyClausesRetrieveUrl(projectId, reportId, params), {
        ...options,
        method: 'GET',
    })
}

export const getTodayReportsPageRetrieveUrl = (projectId: string, reportId: string) => {
    return `/api/projects/${projectId}/today/reports/${reportId}/page/`
}

/**
 * What the Today report page shows for a report: its lead, the proposal and the impact sentence cut to whole sentences, and the pull request it names. Sample report ids return the built-in sample reports. 404 when the report is missing or the person does not have the new navigation. 403 when the person may not read Inbox reports, and a scoped key needs task:read as well, because the page shows the report's signals.
 * @summary Get a report's page
 */
export const todayReportsPageRetrieve = async (
    projectId: string,
    reportId: string,
    options?: RequestInit
): Promise<ReportPageApi> => {
    return apiMutator<ReportPageApi>(getTodayReportsPageRetrieveUrl(projectId, reportId), {
        ...options,
        method: 'GET',
    })
}

export const getTodaySeasonalChecklistRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/today/seasonal_checklist/`
}

/**
 * The active seasonal checklist and its items, in order, with whether each item is already done for this person. 404 when the person does not have the new navigation or the seasonal checklist flag, or when no campaign is active.
 * @summary Get the seasonal checklist
 */
export const todaySeasonalChecklistRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<SeasonalChecklistApi> => {
    return apiMutator<SeasonalChecklistApi>(getTodaySeasonalChecklistRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getTodaySeasonalChecklistProgressUpdateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/today/seasonal_checklist/progress/`
}

/**
 * Replaces the items the person ticked in the active campaign and whether they hid the checklist. Saved per person and project, so it follows them to every device. Item keys the campaign does not have are dropped. 403 when the caller cannot reach the project that owns this environment. 404 when the person does not have the new navigation or the seasonal checklist flag, or when the campaign is not the active one.
 * @summary Save the person's seasonal checklist progress
 */
export const todaySeasonalChecklistProgressUpdate = async (
    projectId: string,
    seasonalProgressApi: SeasonalProgressApi,
    options?: RequestInit
): Promise<SeasonalProgressApi> => {
    return apiMutator<SeasonalProgressApi>(getTodaySeasonalChecklistProgressUpdateUrl(projectId), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(seasonalProgressApi),
    })
}

export const getTodaySeasonalChecklistProgressDestroyUrl = (projectId: string) => {
    return `/api/projects/${projectId}/today/seasonal_checklist/progress/`
}

/**
 * Forgets the items the person ticked and whether they hid the checklist, for the active campaign. Items PostHog sees as done stay done. 403 when the caller cannot reach the project that owns this environment. 404 when the person does not have the new navigation or the seasonal checklist flag, or when no campaign is active.
 * @summary Reset the person's seasonal checklist progress
 */
export const todaySeasonalChecklistProgressDestroy = async (
    projectId: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getTodaySeasonalChecklistProgressDestroyUrl(projectId), {
        ...options,
        method: 'DELETE',
    })
}

export const getTodayWrappedRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/today/wrapped/`
}

/**
 * The project's Wrapped for the year: an animated walk through the products the project used, with one number for each. The Wrapped is made once per project, in the background, after someone starts it. While the status is `computing`, poll every 3 seconds. 404 when the person does not have the new navigation or the Wrapped flag.
 * @summary Get the project's Wrapped
 */
export const todayWrappedRetrieve = async (projectId: string, options?: RequestInit): Promise<WrappedApi> => {
    return apiMutator<WrappedApi>(getTodayWrappedRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getTodayWrappedAudioRetrieveUrl = (projectId: string, params: TodayWrappedAudioRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/today/wrapped/audio/?${stringifiedParams}`
        : `/api/projects/${projectId}/today/wrapped/audio/`
}

/**
 * The voice recording of one narration line of the ready Wrapped, as `audio/mpeg`. Only lines with an `audio` key in the script have one. The response does not support range requests, so load the whole file before you play it.
 * @summary Get the recording of a Wrapped narration line
 */
export const todayWrappedAudioRetrieve = async (
    projectId: string,
    params: TodayWrappedAudioRetrieveParams,
    options?: RequestInit
): Promise<Blob> => {
    return apiMutator<Blob>(getTodayWrappedAudioRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getTodayWrappedGenerateCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/today/wrapped/generate/`
}

/**
 * Starts making the project's Wrapped and returns its state. Does nothing when a Wrapped is computing or ready, so it is safe to call again. A failed Wrapped starts again. Numbers come from queries over the year's data. AI only rewords the narration, and only when the organization allows AI data processing. 404 when the person does not have the new navigation or the Wrapped flag.
 * @summary Start the project's Wrapped
 */
export const todayWrappedGenerateCreate = async (projectId: string, options?: RequestInit): Promise<WrappedApi> => {
    return apiMutator<WrappedApi>(getTodayWrappedGenerateCreateUrl(projectId), {
        ...options,
        method: 'POST',
    })
}
