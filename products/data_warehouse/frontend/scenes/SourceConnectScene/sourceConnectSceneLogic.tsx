import { MakeLogicType, actions, connect, kea, listeners, path, reducers, selectors } from 'kea'
import { forms } from 'kea-forms'
import type { DeepPartial, DeepPartialMap, FieldName, ValidationErrorType } from 'kea-forms'
import { combineUrl, router, urlToAction } from 'kea-router'
import posthog from 'posthog-js'

import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { isUUIDLike } from 'lib/utils/guards'
import { Scene } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import { ApiConfig } from '~/lib/api'
import { Breadcrumb } from '~/types'

import {
    clonePayloadPreservingFiles,
    findUploadedFiles,
    readJsonFile,
} from 'products/data_warehouse/frontend/shared/sourceFieldFiles'
import type { SourceFieldConfig } from 'products/data_warehouse/frontend/types'
import {
    externalDataSourcesSetupCreate,
    externalDataSourcesStoreCredentialsCreate,
    warehouseMigrationsItemsRetrieve,
} from 'products/warehouse_sources/frontend/generated/api'
import {
    SourceConfigResponseApi,
    SourceFieldInputConfigTypeEnumApi,
} from 'products/warehouse_sources/frontend/generated/api.schemas'
import type {
    SourceCredentialApi,
    WarehouseMigrationCreatorApi,
    WarehouseMigrationItemApi,
} from 'products/warehouse_sources/frontend/generated/api.schemas'

import { availableSourcesLogic } from '../NewSourceScene/availableSourcesLogic'
import {
    SSH_FIELD,
    buildKeaFormDefaultFromSourceDetails,
    getErrorsForFields,
    resolveConnectErrorMessage,
} from '../NewSourceScene/sourceWizardLogic'

// Carries the field whose file failed to read/parse so the submit handler can name it in the toast.
class FileUploadParseError extends Error {
    constructor(
        readonly fieldName: string,
        cause: unknown
    ) {
        super(`Could not read the "${fieldName}" file as JSON`, { cause })
        this.name = 'FileUploadParseError'
    }
}

const buildCredentialsPayload = async (
    fields: SourceFieldConfig[],
    formPayload: Record<string, any>
): Promise<Record<string, any>> => {
    const payload: Record<string, any> = {}
    for (const field of fields) {
        payload[field.name] = clonePayloadPreservingFiles(formPayload[field.name])
    }
    for (const { field, container, file } of findUploadedFiles(fields, payload)) {
        try {
            // Assumes we're loading a JSON file, same as the wizard's submit
            container[field.name] = await readJsonFile(file)
        } catch (e) {
            throw new FileUploadParseError(field.name, e)
        }
    }
    return payload
}

// pinned: the connect page event names and properties below feed the agent connect funnel, so renaming breaks it.
const CONNECT_PAGE_VIEWED = 'warehouse source connect page viewed'
const CONNECT_SUBMITTED = 'warehouse source connect submitted'
const CONNECT_SAVED = 'warehouse source connection saved'
const CONNECT_FAILED = 'warehouse source connect failed'
// pinned: these feed the connect index funnel, so renaming breaks it.
const INDEX_SOURCE_CREATED = 'warehouse source connect index source created'
const INDEX_CREATE_FAILED = 'warehouse source connect index create failed'

export type ConnectFailureClass = 'invalid_form' | 'file_unreadable' | 'rejected' | 'server_error' | 'network_error'

const LINK_SOURCE_PATTERN = /^[a-z_]{1,32}$/

// pinned: the connect index sends people to a source's form with these, and its links depend on them.
export const RETURN_TO_PARAM = 'return_to'
export const RETURN_TO_INDEX = 'index'
export const INDEX_LINK_SOURCE = 'connect_index'

/** Kinds and flags only: these events never carry what the user typed. */
function connectEventProperties(
    searchParams: Record<string, any>,
    sourceType: string | null | undefined,
    fromMigration: boolean
): Record<string, string | boolean | null> {
    // The connect_link endpoint sets utm_source to the surface that made the link, such as `wizard`.
    const linkSource = searchParams.utm_source
    return {
        source_type: sourceType ?? null,
        link_source: typeof linkSource === 'string' && LINK_SOURCE_PATTERN.test(linkSource) ? linkSource : null,
        from_migration: fromMigration,
    }
}

function storeFailureProperties(error: any): { error_class: ConnectFailureClass; status_code: number | null } {
    const status = typeof error?.status === 'number' ? error.status : null
    if (status === null) {
        return { error_class: 'network_error', status_code: null }
    }
    return { error_class: status >= 500 ? 'server_error' : 'rejected', status_code: status }
}

const isPlainObject = (value: unknown): value is Record<string, any> =>
    typeof value === 'object' && value !== null && !Array.isArray(value)

function mergeDeep(base: Record<string, any>, overrides: Record<string, any>): Record<string, any> {
    const merged = { ...base }
    for (const [key, value] of Object.entries(overrides)) {
        merged[key] = isPlainObject(value) && isPlainObject(merged[key]) ? mergeDeep(merged[key], value) : value
    }
    return merged
}

const isSwitchOn = (enabled: unknown): boolean => enabled === true || enabled === 'True'

type SelectField = Extract<SourceFieldConfig, { type: 'select' }>
type GroupField = Extract<SourceFieldConfig, { type: 'switch-group' | 'ssh-tunnel' }>

function selectWithDefault(field: SelectField, value: any): any {
    const fallback = field.required ? field.defaultValue : undefined
    if (!field.options.some((option) => (option.fields?.length ?? 0) > 0)) {
        return !value && fallback ? fallback : value
    }
    const group = isPlainObject(value) ? value : {}
    const selection = group.selection ?? fallback
    if (!selection) {
        return value
    }
    const option = field.options.find((candidate) => candidate.value === selection)
    return withShownDefaults(option?.fields ?? [], { ...group, selection })
}

const isGroupField = (field: SourceFieldConfig | undefined): field is GroupField =>
    field?.type === 'switch-group' || field?.type === 'ssh-tunnel'

function groupDefaults(field: GroupField, value: Record<string, any>): Record<string, any> {
    const groupField = field.type === 'ssh-tunnel' ? SSH_FIELD : field
    const config = { fields: [groupField] } as unknown as SourceConfigResponseApi
    return mergeDeep(buildKeaFormDefaultFromSourceDetails({ group: config }).payload[groupField.name], value)
}

function groupWithDefaults(field: GroupField, value: any): any {
    if (!isPlainObject(value)) {
        return value
    }
    if (isSwitchOn(value.enabled)) {
        return withShownDefaults((field.type === 'ssh-tunnel' ? SSH_FIELD : field).fields, value)
    }
    return groupDefaults(field, value)
}

// The API rejects a required select or a turned-off switch group the form never set. Other untouched fields
// stay absent, so a reconnect keeps their stored values and an agent's inline values still apply.
function withShownDefaults(fields: SourceFieldConfig[], payload: Record<string, any>): Record<string, any> {
    const filled = { ...payload }
    for (const field of fields) {
        if (field.type === 'select' && !field.multiple) {
            filled[field.name] = selectWithDefault(field, filled[field.name])
        } else if (isGroupField(field)) {
            filled[field.name] = groupWithDefaults(field, filled[field.name])
        }
    }
    return filled
}

export type ConnectMethod = 'oauth' | 'credentials' | 'both'

const CREDENTIAL_FIELD_TYPES = new Set<string>([
    ...Object.values(SourceFieldInputConfigTypeEnumApi),
    'file-upload',
    'credential-account-select',
])

// The field types a person can fill in, including those behind a select's options. A switch group's fields are
// optional settings, not a way to sign in, so they don't count.
const fillableFieldTypes = (fields: SourceFieldConfig[]): string[] =>
    fields.flatMap((field) =>
        field.type === 'select'
            ? field.options.flatMap((option) => fillableFieldTypes((option.fields ?? []) as SourceFieldConfig[]))
            : [field.type]
    )

export function connectMethod(fields: SourceFieldConfig[]): ConnectMethod {
    const types = fillableFieldTypes(fields)
    const oauth = types.includes('oauth')
    const credentials = types.some((type) => CREDENTIAL_FIELD_TYPES.has(type))
    return oauth && credentials ? 'both' : oauth ? 'oauth' : 'credentials'
}

export interface MigrationParams {
    migrationId: string
    itemId: string
}

export interface PrefilledField {
    label: string
    value: string
}

const humanize = (key: string): string => {
    const words = key.replace(/_/g, ' ')
    return words.charAt(0).toUpperCase() + words.slice(1)
}

/** Every prefilled value as a labeled row, using the source's field labels where the config has them. */
export function prefilledFields(
    fields: SourceFieldConfig[] | undefined,
    prefill: Record<string, any>,
    parents: string[] = []
): PrefilledField[] {
    const rows: PrefilledField[] = []
    for (const [key, value] of Object.entries(prefill)) {
        // oxlint-disable-next-line react-doctor/js-index-maps
        const field = fields?.find((candidate) => candidate.name === key)
        const label = [...parents, field?.label ?? humanize(key)]
        if (isPlainObject(value)) {
            const children =
                field && 'fields' in field
                    ? field.fields
                    : field?.type === 'select'
                      ? (field.options.find((option) => option.value === value.selection)?.fields ?? undefined)
                      : undefined
            rows.push(...prefilledFields(children, value, label))
        } else {
            rows.push({
                label: label.join(' › '),
                value: typeof value === 'boolean' ? (value ? 'Yes' : 'No') : String(value),
            })
        }
    }
    return rows
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface sourceConnectSceneLogicValues {
    availableSources: Record<string, SourceConfigResponseApi> | null // availableSourcesLogic
    availableSourcesLoading: boolean // availableSourcesLogic
    breadcrumbs: Breadcrumb[]
    credentialsForm: Record<string, any>
    credentialsFormAllErrors: Record<string, any>
    credentialsFormChanged: boolean
    credentialsFormErrors: DeepPartialMap<Record<string, any>, ValidationErrorType>
    credentialsFormHasErrors: boolean
    credentialsFormManualErrors: Record<string, any>
    credentialsFormTouched: boolean
    credentialsFormTouches: Record<string, boolean>
    credentialsFormValidationErrors: DeepPartialMap<Record<string, any>, ValidationErrorType>
    isCredentialsFormSubmitting: boolean
    isCredentialsFormValid: boolean
    kind: string | null
    loadedMigrationItemId: string | null
    migrationCreator: WarehouseMigrationCreatorApi | null
    migrationItem: WarehouseMigrationItemApi | null
    migrationParams: MigrationParams | null
    migrationPrefill: Record<string, any> | null
    migrationPrefillLoading: boolean
    oauthRedirectUrl: string | undefined
    prefillConfirmed: boolean
    prefilledFieldRows: PrefilledField[]
    returnToIndex: boolean
    showCredentialsFormErrors: boolean
    sourceConfig: SourceConfigResponseApi | null
    sourceConnectMethod: ConnectMethod | null
    storedCredential: SourceCredentialApi | null
    submitDisabledReason: string | undefined
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface sourceConnectSceneLogicActions {
    clearMigrationPrefill: () => {
        value: true
    }
    clearStoredCredential: () => {
        value: true
    }
    loadMigrationPrefill: (
        migrationId: string,
        itemId: string
    ) => {
        itemId: string
        migrationId: string
    }
    migrationItemLoaded: (item: WarehouseMigrationItemApi) => {
        item: WarehouseMigrationItemApi
    }
    migrationPrefillFailed: () => {
        value: true
    }
    migrationPrefillLoaded: (itemId: string) => {
        itemId: string
    }
    resetCredentialsForm: (values?: Record<string, any>) => {
        values?: Record<string, any>
    }
    setCredentialsFormManualErrors: (errors: Record<string, any>) => {
        errors: Record<string, any>
    }
    setCredentialsFormValue: (
        key: FieldName,
        value: any
    ) => {
        name: FieldName
        value: any
    }
    setCredentialsFormValues: (values: DeepPartial<Record<string, any>>) => {
        values: DeepPartial<Record<string, any>>
    }
    setKind: (kind: string | null) => {
        kind: string | null
    }
    setPrefillConfirmed: (confirmed: boolean) => {
        confirmed: boolean
    }
    setStoredCredential: (credential: SourceCredentialApi) => {
        credential: SourceCredentialApi
    }
    submitCredentialsForm: () => {
        value: boolean
    }
    submitCredentialsFormFailure: (
        error: Error,
        errors: Record<string, any>
    ) => {
        error: Error
        errors: Record<string, any>
    }
    submitCredentialsFormRequest: (credentialsForm: Record<string, any>) => {
        credentialsForm: Record<string, any>
    }
    submitCredentialsFormSuccess: (credentialsForm: Record<string, any>) => {
        credentialsForm: Record<string, any>
    }
    touchCredentialsFormField: (key: string) => {
        key: string
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface sourceConnectSceneLogicMeta {
    __keaTypeGenInternalSelectorTypes: {
        returnToIndex: (searchParams: Record<string, any>) => boolean
        oauthRedirectUrl: (
            sourceConfig: SourceConfigResponseApi | null,
            migrationParams: MigrationParams | null,
            returnToIndex: boolean
        ) => string | undefined
        sourceConnectMethod: (sourceConfig: SourceConfigResponseApi | null) => ConnectMethod | null
        submitDisabledReason: (
            isCredentialsFormSubmitting: boolean,
            migrationPrefill: Record<string, any> | null,
            prefillConfirmed: boolean
        ) => string | undefined
        migrationPrefill: (migrationItem: WarehouseMigrationItemApi | null) => Record<string, any> | null
        migrationCreator: (migrationItem: WarehouseMigrationItemApi | null) => WarehouseMigrationCreatorApi | null
        prefilledFieldRows: (
            sourceConfig: SourceConfigResponseApi | null,
            migrationPrefill: Record<string, any> | null
        ) => PrefilledField[]
        sourceConfig: (
            availableSources: Record<string, SourceConfigResponseApi> | null,
            kind: string | null
        ) => SourceConfigResponseApi | null
        breadcrumbs: (sourceConfig: SourceConfigResponseApi | null) => Breadcrumb[]
    }
}

export type sourceConnectSceneLogicType = MakeLogicType<
    sourceConnectSceneLogicValues,
    sourceConnectSceneLogicActions,
    Record<string, any>,
    sourceConnectSceneLogicMeta
>

export const sourceConnectSceneLogic = kea<sourceConnectSceneLogicType>([
    path(['products', 'dataWarehouse', 'sourceConnectSceneLogic']),
    connect(() => ({
        values: [availableSourcesLogic, ['availableSources', 'availableSourcesLoading']],
    })),
    actions({
        setKind: (kind: string | null) => ({ kind }),
        setStoredCredential: (credential: SourceCredentialApi) => ({ credential }),
        clearStoredCredential: true,
        loadMigrationPrefill: (migrationId: string, itemId: string) => ({ migrationId, itemId }),
        migrationPrefillLoaded: (itemId: string) => ({ itemId }),
        migrationPrefillFailed: true,
        clearMigrationPrefill: true,
        migrationItemLoaded: (item: WarehouseMigrationItemApi) => ({ item }),
        setPrefillConfirmed: (confirmed: boolean) => ({ confirmed }),
    }),
    forms(({ actions, values }) => ({
        credentialsForm: {
            defaults: { payload: {} } as Record<string, any>,
            errors: (formValues) =>
                values.sourceConfig
                    ? getErrorsForFields(values.sourceConfig.fields, {
                          prefix: '',
                          payload: withShownDefaults(values.sourceConfig.fields, formValues.payload ?? {}),
                      })
                    : {},
            submit: async (formValues) => {
                // The person can open another source while a request runs, so the result of this submit
                // uses the source it started with, and is dropped once that form is gone.
                const { sourceConfig, kind, returnToIndex, migrationPrefill, migrationItem } = values
                const stale = (): boolean => values.kind !== kind
                if (!sourceConfig) {
                    return
                }
                // The secret goes to the prefilled server, so the user must confirm that server first.
                if (migrationPrefill && !values.prefillConfirmed) {
                    return
                }
                const eventProperties = connectEventProperties(
                    router.values.searchParams,
                    sourceConfig.name,
                    values.migrationParams !== null
                )
                posthog.capture(CONNECT_SUBMITTED, eventProperties)
                let payload: Record<string, any>
                try {
                    payload = await buildCredentialsPayload(
                        sourceConfig.fields,
                        // Prefilled values are read-only, and the API rejects a payload that changes one.
                        mergeDeep(
                            withShownDefaults(sourceConfig.fields, formValues.payload ?? {}),
                            migrationPrefill ?? {}
                        )
                    )
                } catch (e: any) {
                    posthog.captureException(e)
                    posthog.capture(CONNECT_FAILED, {
                        ...eventProperties,
                        error_class: 'file_unreadable' satisfies ConnectFailureClass,
                        status_code: null,
                    })
                    if (stale()) {
                        return
                    }
                    const fieldName = e instanceof FileUploadParseError ? e.fieldName : null
                    lemonToast.error(
                        fieldName
                            ? `The "${fieldName}" file is not valid — it must be a readable JSON file.`
                            : 'The uploaded file is not valid — it must be a readable JSON file.'
                    )
                    return
                }
                let credential: SourceCredentialApi
                try {
                    credential = await externalDataSourcesStoreCredentialsCreate(String(ApiConfig.getCurrentTeamId()), {
                        source_type: sourceConfig.name,
                        payload,
                        ...(migrationPrefill && migrationItem ? { migration_item_id: migrationItem.id } : {}),
                    })
                } catch (e: any) {
                    // The endpoint tests the credentials against a live connection, so a rejection
                    // is the common case. kea-forms swallows a thrown submit, leaving the button inert.
                    if (e?.status >= 500) {
                        posthog.captureException(e)
                    }
                    posthog.capture(CONNECT_FAILED, { ...eventProperties, ...storeFailureProperties(e) })
                    if (!stale()) {
                        lemonToast.error(resolveConnectErrorMessage(e))
                    }
                    return
                }
                posthog.capture(CONNECT_SAVED, eventProperties)
                if (stale()) {
                    return
                }
                if (!returnToIndex) {
                    actions.setStoredCredential(credential)
                    return
                }
                const sourceType = sourceConfig.name
                try {
                    await externalDataSourcesSetupCreate(String(ApiConfig.getCurrentTeamId()), {
                        source_type: sourceType,
                        payload: { credential_id: credential.credential_id },
                        created_via: 'web',
                    })
                } catch (e: any) {
                    if (e?.status >= 500) {
                        posthog.captureException(e)
                    }
                    posthog.capture(INDEX_CREATE_FAILED, {
                        source_type: sourceType,
                        status_code: typeof e?.status === 'number' ? e.status : null,
                    })
                    if (!stale()) {
                        lemonToast.error(resolveConnectErrorMessage(e))
                    }
                    return
                }
                posthog.capture(INDEX_SOURCE_CREATED, { source_type: sourceType })
                if (!stale()) {
                    router.actions.push(urls.dataWarehouseSourceConnect())
                }
            },
        },
    })),
    reducers({
        kind: [
            null as string | null,
            {
                setKind: (_, { kind }) => kind,
            },
        ],
        storedCredential: [
            null as SourceCredentialApi | null,
            {
                setStoredCredential: (_, { credential }) => credential,
                clearStoredCredential: () => null,
            },
        ],
        migrationParams: [
            null as MigrationParams | null,
            {
                loadMigrationPrefill: (_, { migrationId, itemId }) => ({ migrationId, itemId }),
                clearMigrationPrefill: () => null,
            },
        ],
        migrationPrefillLoading: [
            false,
            {
                loadMigrationPrefill: () => true,
                migrationPrefillLoaded: () => false,
                migrationPrefillFailed: () => false,
                clearMigrationPrefill: () => false,
            },
        ],
        migrationItem: [
            null as WarehouseMigrationItemApi | null,
            {
                loadMigrationPrefill: (state, { itemId }) => (state?.id === itemId ? state : null),
                migrationItemLoaded: (_, { item }) => item,
                clearMigrationPrefill: () => null,
            },
        ],
        prefillConfirmed: [
            false,
            {
                setPrefillConfirmed: (_, { confirmed }) => confirmed,
                migrationItemLoaded: () => false,
                clearMigrationPrefill: () => false,
            },
        ],
        loadedMigrationItemId: [
            null as string | null,
            {
                // Another item resets the form, so the earlier item counts as not loaded any more.
                loadMigrationPrefill: (state, { itemId }) => (state === itemId ? state : null),
                migrationPrefillLoaded: (_, { itemId }) => itemId,
                clearMigrationPrefill: () => null,
            },
        ],
    }),
    selectors({
        // Opened from the found-sources index, the form creates the source and returns there.
        returnToIndex: [
            () => [router.selectors.searchParams],
            (searchParams: Record<string, any>): boolean => searchParams[RETURN_TO_PARAM] === RETURN_TO_INDEX,
        ],
        oauthRedirectUrl: [
            (s) => [s.sourceConfig, s.migrationParams, s.returnToIndex],
            (
                sourceConfig: SourceConfigResponseApi | null,
                migrationParams: MigrationParams | null,
                returnToIndex: boolean
            ): string | undefined =>
                sourceConfig
                    ? combineUrl(urls.dataWarehouseSourceConnect(sourceConfig.name), {
                          ...(migrationParams
                              ? { migration_id: migrationParams.migrationId, migration_item_id: migrationParams.itemId }
                              : {}),
                          ...(returnToIndex ? { [RETURN_TO_PARAM]: RETURN_TO_INDEX } : {}),
                      }).url
                    : undefined,
        ],
        sourceConnectMethod: [
            (s) => [s.sourceConfig],
            (sourceConfig: SourceConfigResponseApi | null): ConnectMethod | null =>
                sourceConfig ? connectMethod(sourceConfig.fields) : null,
        ],
        submitDisabledReason: [
            (s) => [s.isCredentialsFormSubmitting, s.migrationPrefill, s.prefillConfirmed],
            (
                submitting: boolean,
                migrationPrefill: Record<string, any> | null,
                prefillConfirmed: boolean
            ): string | undefined =>
                submitting
                    ? 'Saving…'
                    : migrationPrefill && !prefillConfirmed
                      ? 'Confirm the server above first'
                      : undefined,
        ],
        migrationPrefill: [
            (s) => [s.migrationItem],
            (migrationItem: WarehouseMigrationItemApi | null): Record<string, any> | null => {
                const prefill = migrationItem?.proposal?.prefill
                return prefill && Object.keys(prefill).length > 0 ? prefill : null
            },
        ],
        migrationCreator: [
            (s) => [s.migrationItem],
            (migrationItem: WarehouseMigrationItemApi | null): WarehouseMigrationCreatorApi | null =>
                migrationItem?.created_by ?? null,
        ],
        prefilledFieldRows: [
            (s) => [s.sourceConfig, s.migrationPrefill],
            (
                sourceConfig: SourceConfigResponseApi | null,
                migrationPrefill: Record<string, any> | null
            ): PrefilledField[] =>
                migrationPrefill
                    ? prefilledFields(sourceConfig?.fields as SourceFieldConfig[] | undefined, migrationPrefill)
                    : [],
        ],
        sourceConfig: [
            (s) => [s.availableSources, s.kind],
            (
                availableSources: Record<string, SourceConfigResponseApi> | null,
                kind: string | null
            ): SourceConfigResponseApi | null => {
                if (!availableSources || !kind) {
                    return null
                }
                return (
                    Object.values(availableSources).find(
                        (config) => config.name.toLowerCase() === kind.toLowerCase()
                    ) ?? null
                )
            },
        ],
        breadcrumbs: [
            (s) => [s.sourceConfig],
            (sourceConfig: SourceConfigResponseApi | null): Breadcrumb[] => [
                {
                    key: Scene.Sources,
                    name: 'Sources',
                    path: urls.sources(),
                    iconType: 'data_pipeline',
                },
                {
                    key: Scene.DataWarehouseSourceConnect,
                    name: sourceConfig ? `Connect ${sourceConfig.label ?? sourceConfig.name}` : 'Connect source',
                    iconType: 'data_pipeline',
                },
            ],
        ],
    }),
    listeners(({ actions, values }) => ({
        setCredentialsFormValue: ({ name, value }) => {
            // Turning a switch group on shows its fields. Seed their defaults, as the wizard does, so a nested
            // switch such as "Require TLS" shows the state the API applies when it is left alone.
            const path = Array.isArray(name) ? name : [name]
            if (path.length !== 3 || path[0] !== 'payload' || path[2] !== 'enabled' || !isSwitchOn(value)) {
                return
            }
            const field = values.sourceConfig?.fields.find((candidate) => candidate.name === path[1])
            if (isGroupField(field)) {
                const current = values.credentialsForm.payload?.[field.name]
                actions.setCredentialsFormValue(
                    ['payload', field.name],
                    groupDefaults(field, isPlainObject(current) ? current : {})
                )
            }
        },
        submitCredentialsFormFailure: () => {
            posthog.capture(CONNECT_FAILED, {
                ...connectEventProperties(
                    router.values.searchParams,
                    values.sourceConfig?.name ?? values.kind,
                    values.migrationParams !== null
                ),
                error_class: 'invalid_form' satisfies ConnectFailureClass,
                status_code: null,
            })
        },
        loadMigrationPrefill: async ({ migrationId, itemId }, breakpoint) => {
            // Coming back to the same link must not overwrite what the user typed.
            if (values.loadedMigrationItemId === itemId) {
                actions.migrationPrefillLoaded(itemId)
                return
            }
            // A new item: nothing typed or saved for another connection carries over.
            actions.resetCredentialsForm()
            actions.clearStoredCredential()
            let item: Awaited<ReturnType<typeof warehouseMigrationsItemsRetrieve>>
            try {
                item = await warehouseMigrationsItemsRetrieve(String(ApiConfig.getCurrentTeamId()), migrationId, itemId)
            } catch (e: any) {
                breakpoint()
                if (values.migrationParams?.itemId !== itemId) {
                    return
                }
                // The user can still fill the form by hand, so only a server error gets reported.
                if (e?.status >= 500) {
                    posthog.captureException(e)
                }
                actions.migrationPrefillFailed()
                lemonToast.error("Couldn't load the connection details from Fivetran. You can still fill them in.", {
                    button: { label: 'Try again', action: () => actions.loadMigrationPrefill(migrationId, itemId) },
                })
                return
            }
            // A newer link may have replaced this one, or the user left the link, while the request ran.
            breakpoint()
            if (values.migrationParams?.itemId !== itemId) {
                return
            }
            actions.migrationItemLoaded(item)
            const prefill = item.proposal?.prefill
            if (prefill) {
                // Deep, so what the user typed for this item while the request ran stays.
                actions.setCredentialsFormValues({
                    payload: mergeDeep(values.credentialsForm.payload ?? {}, prefill),
                })
            }
            actions.migrationPrefillLoaded(itemId)
        },
    })),
    urlToAction(({ actions, values }) => ({
        [urls.dataWarehouseSourceConnect()]: (_, searchParams, hashParams) => {
            const { kind, ...rest } = searchParams
            // Links from before the form moved under the index name the source in `kind`. Agents keep
            // handing them out for a day, so they still open the form.
            if (typeof kind === 'string' && kind) {
                router.actions.replace(urls.dataWarehouseSourceConnect(kind), rest, hashParams)
                return
            }
            // The index and the forms share this logic, so the next form opened from the index must
            // not keep this one's values, such as a password.
            actions.resetCredentialsForm()
            actions.clearStoredCredential()
            actions.setKind(null)
        },
        [`${urls.dataWarehouseSourceConnect()}/:kind`]: ({ kind: pathKind }, searchParams) => {
            const kind = pathKind ?? null
            // A hash change (the side panel opening) runs this again, and must not count as a second visit.
            const kindChanged = kind !== values.kind
            if (kindChanged && values.kind !== null) {
                // The index sends people from one source's form to the next, and none may keep another's values.
                actions.resetCredentialsForm()
                actions.clearStoredCredential()
            }
            actions.setKind(kind)
            const { migration_id: migrationId, migration_item_id: itemId } = searchParams
            // Both go into a request path, so anything but an id is ignored.
            const fromMigration =
                typeof migrationId === 'string' &&
                typeof itemId === 'string' &&
                isUUIDLike(migrationId) &&
                isUUIDLike(itemId)
            if (kindChanged) {
                posthog.capture(
                    CONNECT_PAGE_VIEWED,
                    connectEventProperties(searchParams, values.sourceConfig?.name ?? kind, fromMigration)
                )
            }
            if (fromMigration) {
                actions.loadMigrationPrefill(migrationId, itemId)
            } else if (values.migrationParams) {
                // Leaving a migration link: its details and saved credential must not stay on the plain form.
                actions.resetCredentialsForm()
                actions.clearStoredCredential()
                actions.clearMigrationPrefill()
            }
        },
    })),
])
