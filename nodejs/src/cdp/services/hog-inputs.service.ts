import { Counter } from 'prom-client'

import { HogVMErrorKind, HogVMException, convertHogToJS } from '@posthog/hogvm'

import { CyclotronInputType } from '~/cdp/schema/cyclotron'
import { ACCESS_TOKEN_PLACEHOLDER } from '~/common/config/constants'
import { logger } from '~/common/utils/logger'

import {
    HogFunctionInvocationGlobals,
    HogFunctionInvocationGlobalsWithInputs,
    HogFunctionType,
    IntegrationType,
} from '../types'
import {
    INTEGRATION_AUTH,
    ResolvedCredential,
    appliesIntegrationCredential,
    credentialAuthCounter,
    credentialAuthEnforcedTeams,
    credentialHandle,
    publicIntegrationConfig,
} from '../utils/credential-auth'
import { throwIfDeadlinePassed } from '../utils/deadline'
import { EncryptedFields } from '../utils/encryption-utils'
import {
    HogConfigurationError,
    hogVMErrorKindOf,
    isHogLimitError,
    isHogVMErrorKind,
    withBytecodeContract,
} from '../utils/hog-error-classification'
import { execHog } from '../utils/hog-exec'
import {
    INTEGRATION_REF_KEY,
    IntegrationInputRef,
    isIntegrationRef,
    isSignedIntegrationRef,
    markServerResolvedIntegration,
} from '../utils/integration-input-refs'
import { LiquidRenderBudget, LiquidRenderer } from '../utils/liquid'
import { NATIVE_PUSH_TEMPLATE_ID, getDevicePushSubscriptionToken } from '../utils/push-subscription-utils'
import { IntegrationManagerService } from './managers/integration-manager.service'
import { PreferencesTokenSource, RecipientTokensService } from './messaging/recipient-tokens.service'

export const EXTEND_OBJECT_KEY = '$$_extend_object'

const EMAIL_INPUT_TYPES = ['native_email', 'email']

// Email fields that become headers or the plain-text part, where an HTML entity shows up literally.
// `html` and `preheader` are not here: both are written into the HTML body, so their output stays escaped.
const EMAIL_PLAIN_TEXT_FIELDS = [
    'subject',
    'text',
    'replyTo',
    'cc',
    'bcc',
    'to.email',
    'to.name',
    'from.email',
    'from.name',
]

const ACCESS_TOKEN_PLACEHOLDER_PURPOSE = 'integration-access-token-placeholder'

const accessTokenPlaceholderBase = (integrationId: number): string => `${ACCESS_TOKEN_PLACEHOLDER}${integrationId}`

const signedAccessTokenPlaceholder = (base: string, signature: string): string => `${base}_${signature.slice(0, 32)}`

export type BuildInputsOptions = { recipientIdentifier?: (email: string) => string | Promise<string> }

export class HogInputsService {
    private readonly credentialAuthEnforced: (teamId: number) => boolean

    constructor(
        private integrationManager: IntegrationManagerService,
        private recipientTokensService: RecipientTokensService | undefined,
        private encryptedFields: EncryptedFields,
        credentialAuthEnforceTeams = ''
    ) {
        this.credentialAuthEnforced = credentialAuthEnforcedTeams(credentialAuthEnforceTeams)
    }

    public async buildInputs(
        hogFunction: HogFunctionType,
        globals: HogFunctionInvocationGlobals,
        additionalInputs?: Record<string, any>,
        preferencesTokenSource?: PreferencesTokenSource,
        signal?: AbortSignal,
        { recipientIdentifier = (email: string) => email }: BuildInputsOptions = {}
    ): Promise<Record<string, any>> {
        // TODO: Load the values from the integrationManager
        const newGlobals: HogFunctionInvocationGlobalsWithInputs = {
            ...globals,
            inputs: {},
        }
        const ownInputs: HogFunctionType['inputs'] = {
            // Include the inputs from the hog function
            ...hogFunction.inputs,
            ...hogFunction.encrypted_inputs,
            // Plus any additional inputs
            ...additionalInputs,
        }
        const inputs: HogFunctionType['inputs'] = {
            ...ownInputs,
            // and decode any integration inputs (and push subscription inputs when newGlobals provided)
            ...(await this.loadIntegrationInputs(hogFunction, newGlobals, { throwIfMissingIn: ownInputs })),
        }

        // One budget for the whole invocation, so many small liquid leaves cannot add up to a stall.
        const liquidBudget = new LiquidRenderBudget(signal)

        // Build a lookup of schema types for rendering and post-render coercion
        const schemaTypes: Record<string, string> = {}
        const secretKeys = new Set<string>()
        for (const schema of hogFunction.inputs_schema ?? []) {
            schemaTypes[schema.key] = schema.type
            if (schema.secret) {
                secretKeys.add(schema.key)
            }
        }

        const _formatInput = async (input: CyclotronInputType, key: string): Promise<any> => {
            throwIfDeadlinePassed(signal)
            const templating = input.templating ?? 'hog'

            if (templating === 'liquid') {
                let value = input.value
                // `design` is the email editor's state and is never sent. Its JSON-encoded strings escape quotes
                // as \", which Liquid cannot parse. validation.py drops it the same way before it compiles hog.
                if (EMAIL_INPUT_TYPES.includes(schemaTypes[key]) && value?.design !== undefined) {
                    const { design: _design, ...rest } = value
                    value = rest
                }
                // A device shows push text literally, so an HTML entity would reach the person as written.
                const plainTextKeys = EMAIL_INPUT_TYPES.includes(schemaTypes[key])
                    ? new Set(EMAIL_PLAIN_TEXT_FIELDS.map((field) => `${key}.${field}`))
                    : hogFunction.template_id === NATIVE_PUSH_TEMPLATE_ID
                      ? new Set([key])
                      : undefined
                try {
                    const rendered = formatLiquidInput(value, newGlobals, key, liquidBudget, plainTextKeys)
                    throwIfDeadlinePassed(signal)
                    return rendered
                } catch (error) {
                    throwIfDeadlinePassed(signal)
                    const isSecret =
                        secretKeys.has(key) ||
                        (!!hogFunction.encrypted_inputs && Object.hasOwn(hogFunction.encrypted_inputs, key))
                    throw isSecret ? redactSecretLiquidError(error, key) : error
                }
            }
            if (templating === 'hog' && input?.bytecode) {
                try {
                    return await formatHogInput(input.bytecode, newGlobals, key, signal)
                } catch (error) {
                    if (error === signal?.reason) {
                        throw error
                    }
                    throw withBytecodeContract(error, input.bytecode_contract)
                }
            }

            return input.value
        }

        // Add unsubscribe url if we have an email input here
        const emailInputSchema = hogFunction.inputs_schema?.find((input) => EMAIL_INPUT_TYPES.includes(input.type))
        const emailInput = hogFunction.inputs?.[emailInputSchema?.key ?? '']

        if (emailInputSchema && emailInput) {
            if (!this.recipientTokensService) {
                throw new Error('HogInputsService was constructed without messaging preference URL support')
            }
            // If we have an email value then we template it out to get the email address
            const emailValue = await _formatInput(emailInput, emailInputSchema.key)
            if (emailValue?.to?.email) {
                const identifier = recipientIdentifier(emailValue.to.email)
                const recipient = {
                    team_id: hogFunction.team_id,
                    identifier: typeof identifier === 'string' ? identifier : await identifier,
                }
                newGlobals.unsubscribe_url = this.recipientTokensService.generatePreferencesUrl(
                    recipient,
                    preferencesTokenSource
                )
                newGlobals.unsubscribe_url_one_click = this.recipientTokensService.generateOneClickUnsubscribeUrl(
                    recipient,
                    preferencesTokenSource
                )
            }
        }

        const orderedInputs = Object.entries(inputs ?? {}).sort(([_k1, input1], [_k2, input2]) => {
            return (input1?.order ?? -1) - (input2?.order ?? -1)
        })

        for (const [key, input] of orderedInputs) {
            if (!input) {
                continue
            }

            let inputsResult = await _formatInput(input, key)

            // Safety net: coerce string results to booleans for boolean schema fields.
            // Handles edge cases where Liquid templating returns strings for boolean fields.
            if (schemaTypes[key] === 'boolean' && typeof inputsResult === 'string') {
                const lower = inputsResult.trim().toLowerCase()
                inputsResult = lower === 'true' || lower === '1'
            }

            newGlobals.inputs[key] = inputsResult
        }

        return newGlobals.inputs
    }

    public async buildInputsWithGlobals(
        hogFunction: HogFunctionType,
        globals: HogFunctionInvocationGlobals,
        additionalInputs?: Record<string, any>,
        preferencesTokenSource?: PreferencesTokenSource,
        signal?: AbortSignal,
        options?: BuildInputsOptions
    ): Promise<HogFunctionInvocationGlobalsWithInputs> {
        return {
            ...globals,
            inputs: await this.buildInputs(
                hogFunction,
                globals,
                additionalInputs,
                preferencesTokenSource,
                signal,
                options
            ),
        }
    }

    private resolvePushSubscriptionInputs(
        hogFunction: HogFunctionType,
        integrationInputs: Record<string, { value: Record<string, any> | Record<string, any>[] | null }>,
        newGlobals: HogFunctionInvocationGlobalsWithInputs
    ): Record<string, { value: string | null }> {
        const result: Record<string, { value: string | null }> = {}
        const personProperties = newGlobals.person?.properties

        const appIdentifier = getAppIdentifierForPush(integrationInputs)

        hogFunction.inputs_schema?.forEach((schema) => {
            if (schema.type !== 'push_subscription') {
                return
            }

            if (!appIdentifier) {
                logger.warn('🦔', '[HogInputsService] No push integration found for push subscription input', {
                    hogFunctionId: hogFunction.id,
                    hogFunctionName: hogFunction.name,
                    teamId: hogFunction.team_id,
                    inputKey: schema.key,
                })
                result[schema.key] = { value: null }
                return
            }

            const token = getDevicePushSubscriptionToken(personProperties, appIdentifier, this.encryptedFields)
            result[schema.key] = { value: token }
        })

        return result
    }

    // The fetch step swaps these values for the token wherever they appear in the request, so they must not be
    // something a request can contain unless the function read it from these inputs.
    private accessTokenPlaceholder(integrationId: number): string {
        const base = accessTokenPlaceholderBase(integrationId)
        return signedAccessTokenPlaceholder(base, this.encryptedFields.sign(ACCESS_TOKEN_PLACEHOLDER_PURPOSE, base))
    }

    public acceptedAccessTokenPlaceholders(integrationId: number): string[] {
        const base = accessTokenPlaceholderBase(integrationId)
        return this.encryptedFields
            .signatures(ACCESS_TOKEN_PLACEHOLDER_PURPOSE, base)
            .map((signature) => signedAccessTokenPlaceholder(base, signature))
    }

    // IMPORTANT: Check the team ID is correct — never resolve an integration from another team.
    // A queued job resolves its reference here again, so it gets the same shape as the first build.
    private resolveIntegration(
        integration: IntegrationType | null | undefined,
        hogFunction: HogFunctionType,
        inputKey: string,
        { multi, countLegacy, decryptFailed = false }: { multi: boolean; countLegacy: boolean; decryptFailed?: boolean }
    ): Record<string, any> | null {
        if (!integration || integration.team_id !== hogFunction.team_id) {
            return null
        }
        // A `posthog` connection holds its creator's grant into another project, and only the creator
        // may use it. A function runs for the whole team, so resolving one would hand that grant to
        // every member who can edit or test functions.
        if (integration.kind === 'posthog') {
            return null
        }
        if (isWarehouseSourceIntegration(integration)) {
            return null
        }
        // An undecryptable field still holds ciphertext, so never hand out the secrets. The id stays so a
        // per-channel push send can fail just this channel.
        if (decryptFailed) {
            const config = appliesIntegrationCredential(integration.kind)
                ? publicIntegrationConfig(integration.config, integration.sensitive_config)
                : integration.config
            return markServerResolvedIntegration({ $integration_id: integration.id, ...config })
        }
        // The kind decides, because a schema edit can drop `auth` or add a second input on the same connection.
        // A transformation can't fetch, so it never needs the token, only a way to copy it into an event.
        if (appliesIntegrationCredential(integration.kind)) {
            const declaresAuth = allInputSchemas(hogFunction).some((schema) => schema.key === inputKey && schema.auth)
            if (
                declaresAuth ||
                hogFunction.type === 'transformation' ||
                this.credentialAuthEnforced(hogFunction.team_id)
            ) {
                return markServerResolvedIntegration({
                    $integration_id: integration.id,
                    ...publicIntegrationConfig(integration.config, integration.sensitive_config),
                    ...(multi ? {} : credentialHandle(inputKey)),
                })
            }
            if (countLegacy) {
                credentialAuthCounter.inc({ outcome: 'legacy_integration', mode: 'observe' })
            }
        }
        return markServerResolvedIntegration({
            $integration_id: integration.id,
            ...integration.config,
            ...integration.sensitive_config,
            ...(integration.sensitive_config.access_token || integration.config?.access_token
                ? {
                      access_token: this.accessTokenPlaceholder(integration.id),
                      access_token_raw: integration.sensitive_config.access_token ?? integration.config?.access_token,
                  }
                : {}),
        })
    }

    /**
     * Puts the resolved integration back in place of each reference that the job queue stored.
     * Inputs of jobs queued before references existed hold the resolved values, so they pass through unchanged.
     * A reference must carry a valid server signature, and a reference without one fails the invocation.
     * Returns the same object when there is no reference to resolve.
     */
    public async resolveIntegrationRefs(
        hogFunction: HogFunctionType,
        inputs: Record<string, any>
    ): Promise<Record<string, any>> {
        // Only an integration input holds a value that the server resolved, and only with an integration the
        // function config selects for that key. A reference elsewhere came from event data (a mapping can reuse an
        // integration key for event JSON), and resolving it would put a secret where the event sender chose.
        const configuredIds = configuredIntegrationIds(hogFunction)
        const refEntries = Object.entries(inputs).filter(
            ([key, value]) =>
                configuredIds.has(key) &&
                (isIntegrationRef(value) || (Array.isArray(value) && value.some(isIntegrationRef)))
        )
        if (refEntries.length === 0) {
            return inputs
        }

        // Mapping B can use mapping A's integration key for event JSON, so the config check alone lets an event
        // name an integration that the function selects elsewhere. The signature proves the server wrote the ref.
        const isTrustedRef = (key: string, ref: IntegrationInputRef): boolean =>
            Boolean(configuredIds.get(key)?.has(String(ref[INTEGRATION_REF_KEY]))) &&
            isSignedIntegrationRef(this.encryptedFields, hogFunction.team_id, key, ref)

        const ids = refEntries.flatMap(([key, value]) =>
            (Array.isArray(value) ? value : [value])
                .filter(isIntegrationRef)
                .filter((ref) => isTrustedRef(key, ref))
                .map((ref) => ref[INTEGRATION_REF_KEY])
        )
        const integrations = await this.integrationManager.getMany(ids)
        const decryptFailures = await this.integrationManager.getDecryptFailures(ids)

        // An empty value would reach the third party as a request with no credentials, so a reference that
        // does not resolve fails the invocation.
        const resolveRef = (key: string, value: unknown, multi: boolean): unknown => {
            if (!isIntegrationRef(value)) {
                return value
            }
            const resolved = isTrustedRef(key, value)
                ? this.resolveIntegration(integrations[value[INTEGRATION_REF_KEY]], hogFunction, key, {
                      multi,
                      countLegacy: false,
                  })
                : null
            if (resolved && (decryptFailures[value[INTEGRATION_REF_KEY]]?.length ?? 0) > 0) {
                throw new HogConfigurationError(decryptIntegrationMessage(key))
            }
            if (!resolved) {
                throw new HogConfigurationError(
                    `The integration for input '${key}' could not be loaded. It may have been deleted. Select a connected integration for this input.`
                )
            }
            return resolved
        }

        const resolvedInputs = { ...inputs }
        for (const [key, value] of refEntries) {
            resolvedInputs[key] = Array.isArray(value)
                ? value.map((item) => resolveRef(key, item, true))
                : resolveRef(key, value, false)
        }
        return resolvedInputs
    }

    public async loadIntegrationInputs(
        hogFunction: HogFunctionType,
        newGlobals?: HogFunctionInvocationGlobalsWithInputs,
        // Loading covers every mapping, so only the inputs this invocation uses may fail it.
        options?: { throwIfMissingIn?: HogFunctionType['inputs'] }
    ): Promise<Record<string, { value: Record<string, any> | Record<string, any>[] | null }>> {
        // Single integration inputs map a key to one id; integration_multi maps a key to a list of ids.
        const singleInputsToLoad: Record<string, number> = {}
        const multiInputsToLoad: Record<string, number[]> = {}

        const allSchemas = allInputSchemas(hogFunction)
        const allInputs: Record<string, CyclotronInputType | null | undefined> = {
            ...hogFunction.inputs,
        }
        for (const mapping of hogFunction.mappings ?? []) {
            Object.assign(allInputs, mapping.inputs)
        }

        allSchemas.forEach((schema) => {
            const value = allInputs[schema.key]?.value
            if (schema.type === 'integration') {
                if (value && typeof value === 'number') {
                    singleInputsToLoad[schema.key] = value
                }
            } else if (schema.type === 'integration_multi') {
                if (Array.isArray(value)) {
                    const ids = value.filter((v): v is number => typeof v === 'number')
                    if (ids.length > 0) {
                        multiInputsToLoad[schema.key] = ids
                    }
                }
            }
        })

        const allIds = [...Object.values(singleInputsToLoad), ...Object.values(multiInputsToLoad).flat()]
        if (allIds.length === 0) {
            return {}
        }

        const integrations = await this.integrationManager.getMany(allIds)
        const decryptFailures = await this.integrationManager.getDecryptFailures(allIds)
        const returnInputs: Record<string, { value: Record<string, any> | Record<string, any>[] | null }> = {}

        const resolveIntegration = (id: number, inputKey: string, multi: boolean): Record<string, any> | null =>
            this.resolveIntegration(integrations[id], hogFunction, inputKey, {
                multi,
                countLegacy: Boolean(newGlobals),
                decryptFailed: (decryptFailures[id]?.length ?? 0) > 0,
            })

        Object.entries(singleInputsToLoad).forEach(([key, id]) => {
            // Without this the template runs with an empty connection, and a URL built from it fails far from the cause.
            const isUsed = options?.throwIfMissingIn?.[key]?.value === id
            if (isUsed && (!integrations[id] || integrations[id].team_id !== hogFunction.team_id)) {
                throw new HogConfigurationError(
                    `The integration for input '${key}' no longer exists. It may have been deleted. Select a connected integration for this input.`
                )
            }
            if (isUsed && isWarehouseSourceIntegration(integrations[id])) {
                throw new HogConfigurationError(warehouseIntegrationMessage(key))
            }
            if (isUsed && (decryptFailures[id]?.length ?? 0) > 0) {
                throw new HogConfigurationError(decryptIntegrationMessage(key))
            }
            returnInputs[key] = { value: resolveIntegration(id, key, false) }
        })

        Object.entries(multiInputsToLoad).forEach(([key, ids]) => {
            const usedValue = options?.throwIfMissingIn?.[key]?.value
            const usedIds = Array.isArray(usedValue) ? usedValue : []
            // Only classify this team's rows, so another team's IDs can't be probed through the error.
            if (
                ids.some(
                    (id) =>
                        usedIds.includes(id) &&
                        integrations[id]?.team_id === hogFunction.team_id &&
                        isWarehouseSourceIntegration(integrations[id])
                )
            ) {
                throw new HogConfigurationError(warehouseIntegrationMessage(key))
            }
            returnInputs[key] = { value: ids.map((id) => resolveIntegration(id, key, true)).filter((v) => v !== null) }
        })

        if (newGlobals) {
            const pushSubscriptionInputs = this.resolvePushSubscriptionInputs(hogFunction, returnInputs, newGlobals)
            Object.assign(returnInputs, pushSubscriptionInputs)
        }

        return returnInputs
    }

    public async resolveCredential(
        hogFunction: HogFunctionType,
        inputKey: string
    ): Promise<{ credential: ResolvedCredential } | { error: string }> {
        // Code can build a handle by hand, so a non-connection input that holds an integration's id must not resolve.
        if (!allInputSchemas(hogFunction).some((schema) => schema.key === inputKey && schema.type === 'integration')) {
            return { error: `Input ${inputKey} is not a connection, so PostHog can't apply its credential.` }
        }
        const mergedInputs: Record<string, CyclotronInputType | null | undefined> = { ...hogFunction.inputs }
        for (const mapping of hogFunction.mappings ?? []) {
            Object.assign(mergedInputs, mapping.inputs)
        }
        const id = ownInput(mergedInputs, inputKey)?.value
        const integration = typeof id === 'number' ? (await this.integrationManager.getMany([id]))[id] : undefined
        if (
            !integration ||
            integration.team_id !== hogFunction.team_id ||
            integration.kind === 'posthog' ||
            isWarehouseSourceIntegration(integration)
        ) {
            return { error: `The integration for input ${inputKey} can't be used. Select a connected integration.` }
        }
        if (((await this.integrationManager.getDecryptFailures([integration.id]))[integration.id]?.length ?? 0) > 0) {
            return { error: decryptIntegrationMessage(inputKey) }
        }
        const rule = appliesIntegrationCredential(integration.kind) ? INTEGRATION_AUTH[integration.kind] : undefined
        if (!rule) {
            return { error: `PostHog can't apply the credentials of a ${integration.kind} connection to a request.` }
        }
        const fields = { ...integration.config, ...integration.sensitive_config }
        const { declaration } = rule
        const secret = fields[declaration.password_field ?? declaration.field ?? 'access_token']
        const username = declaration.username_field ? fields[declaration.username_field] : undefined
        if (typeof secret !== 'string') {
            return { error: `The integration for input ${inputKey} has no credential. Connect it again.` }
        }
        return {
            credential: {
                inputKey,
                declaration,
                origins: rule.origins(integration.config ?? {}),
                secret,
                ...(typeof username === 'string' ? { username } : {}),
            },
        }
    }
}

// Reads only own entries, because `inputs['__proto__']` on an object without that key returns `Object.prototype`.
function ownInput(
    inputs: Record<string, CyclotronInputType | null | undefined> | null | undefined,
    key: string
): CyclotronInputType | undefined {
    return inputs && Object.hasOwn(inputs, key) ? (inputs[key] ?? undefined) : undefined
}

const allInputSchemas = (hogFunction: HogFunctionType): NonNullable<HogFunctionType['inputs_schema']> => [
    ...(hogFunction.inputs_schema ?? []),
    ...(hogFunction.mappings?.flatMap((m) => m.inputs_schema ?? []) ?? []),
]

// For each integration input key, the ids that the function config or any of its mappings selects.
const configuredIntegrationIds = (hogFunction: HogFunctionType): Map<string, Set<string>> => {
    const integrationKeys = new Set(
        allInputSchemas(hogFunction)
            .filter((schema) => schema.type === 'integration' || schema.type === 'integration_multi')
            .map((schema) => schema.key)
    )
    const ids = new Map<string, Set<string>>([...integrationKeys].map((key) => [key, new Set<string>()]))
    for (const inputs of [hogFunction.inputs, ...(hogFunction.mappings ?? []).map((m) => m.inputs)]) {
        for (const [key, input] of Object.entries(inputs ?? {})) {
            const keyIds = ids.get(key)
            if (!keyIds) {
                continue
            }
            for (const id of Array.isArray(input?.value) ? input.value : [input?.value]) {
                if (typeof id === 'number' || (typeof id === 'string' && id.length > 0)) {
                    keyIds.add(String(id))
                }
            }
        }
    }
    return ids
}

// A row with the `warehouse_source_type` key holds data warehouse source credentials. They are never Hog function
// inputs. This matches the Python check: the key blocks with any value, and a config that is not an object blocks too.
const isWarehouseSourceIntegration = (integration: { config?: unknown } | null | undefined): boolean => {
    const config = integration?.config
    if (config === null || config === undefined) {
        return false
    }
    if (typeof config !== 'object' || Array.isArray(config)) {
        return true
    }
    return 'warehouse_source_type' in config
}

const warehouseIntegrationMessage = (key: string): string =>
    `The integration for input '${key}' can't be used as a function input. Select a different integration for this input.`

const decryptIntegrationMessage = (key: string): string =>
    `The integration for input '${key}' could not be decrypted. Reconnect the integration.`

export const formatHogInput = async (
    bytecode: any,
    globals: HogFunctionInvocationGlobalsWithInputs,
    key?: string,
    signal?: AbortSignal
): Promise<any> => {
    // Similar to how we generate the bytecode by iterating over the values,
    // here we iterate over the object and replace the bytecode with the actual values
    // bytecode is indicated as an array beginning with ["_H"] (versions 1+) or ["_h"] (version 0)

    if (bytecode === null || bytecode === undefined) {
        return bytecode // Preserve null and undefined values
    }

    if (Array.isArray(bytecode) && (bytecode[0] === '_h' || bytecode[0] === '_H')) {
        const { execResult: result, error } = await execHog(bytecode, { globals }, signal)
        if (!result || error) {
            throw error ?? result?.error
        }
        if (!result?.finished) {
            // An uncaught hog exception comes back as an unfinished run with the error attached.
            // Other VM messages can echo an argument, and an argument can be a secret input.
            const message: string = result?.error?.message ?? ''
            const detail = message.startsWith('Global variable not found') ? `: ${message}` : ''
            // Only the kind travels, so the caller can classify the failure. The VM error itself stays
            // behind: a serialized cause chain would print its message, and that can hold a secret.
            const kind: unknown = result?.error?.kind
            const cause = isHogVMErrorKind(kind)
                ? new HogVMException(`Input field ${key} could not be evaluated`, kind)
                : undefined
            throw new Error(`Could not execute bytecode for input field: ${key}${detail}`, { cause })
        }
        return convertHogToJS(result.result)
    }

    if (Array.isArray(bytecode)) {
        return await Promise.all(bytecode.map((item) => formatHogInput(item, globals, key, signal)))
    } else if (typeof bytecode === 'object' && bytecode !== null) {
        let ret: Record<string, any> = {}

        if (bytecode[EXTEND_OBJECT_KEY]) {
            const res = await formatHogInput(bytecode[EXTEND_OBJECT_KEY], globals, key, signal)
            if (res && typeof res === 'object') {
                ret = {
                    ...res,
                }
            }
        }

        await Promise.all(
            Object.entries(bytecode).map(async ([subkey, value]) => {
                if (subkey === EXTEND_OBJECT_KEY) {
                    return
                }
                ret[subkey] = await formatHogInput(value, globals, key ? `${key}.${subkey}` : subkey, signal)
            })
        )

        return ret
    }

    return bytecode
}

const liquidRenderFailures = new Counter({
    name: 'cdp_liquid_render_failures_total',
    help: 'Liquid inputs that failed to render, by reason',
    labelNames: ['reason'],
})

const LIQUID_LIMIT_REASONS: [string, string][] = [
    ['template render limit', 'time'],
    ['memory alloc limit', 'memory'],
    ['output limit', 'output'],
    ['parse length limit', 'parse_length'],
]

// Exported at 0 from startup, so a restarted pod shows a counter reset instead of hiding the failures
// it counts before its first scrape.
for (const reason of [...LIQUID_LIMIT_REASONS.map(([, reason]) => reason), 'data', 'contract']) {
    liquidRenderFailures.inc({ reason }, 0)
}

const liquidFailureReason = (message: string, kind: HogVMErrorKind): string =>
    kind === 'limit' ? (LIQUID_LIMIT_REASONS.find(([text]) => message.includes(text))?.[1] ?? kind) : kind

const REDACTED_SECRET_LIMIT_TIMEOUT = new WeakMap<Error, boolean>()

// Only the time limit can pass on another attempt. The other limits fail the same way every time.
export const isLiquidRenderTimeout = (error: unknown): boolean => {
    if (!(error instanceof Error)) {
        return false
    }
    const redactedTimeout = REDACTED_SECRET_LIMIT_TIMEOUT.get(error)
    if (redactedTimeout !== undefined) {
        return redactedTimeout
    }
    return isHogLimitError(error) && liquidFailureReason(error.message, 'limit') === 'time'
}

/**
 * A parse error or a refused filter fails the template on every event. Any other render error is
 * the template meeting this event's values, so another event may pass. A budget is a limit.
 */
const liquidErrorKind = (error: unknown): HogVMErrorKind => {
    const { name, message } = error instanceof Error ? error : { name: '', message: String(error) }
    if (name === 'ParseError' || name === 'TokenizationError') {
        return 'contract'
    }
    if (message.includes('limit exceeded')) {
        return 'limit'
    }
    if (name === 'RenderError' && !message.includes('is not supported')) {
        return 'data'
    }
    return 'contract'
}

// A key is plain text when it or any object it sits in is listed, such as `data.url` under `data`.
const isPlainTextKey = (key: string | undefined, plainTextKeys: ReadonlySet<string> | undefined): boolean => {
    let current = key
    while (current && plainTextKeys) {
        if (plainTextKeys.has(current)) {
            return true
        }
        const dot = current.lastIndexOf('.')
        current = dot === -1 ? undefined : current.slice(0, dot)
    }
    return false
}

const redactSecretLiquidError = (error: unknown, key: string): unknown => {
    const kind = hogVMErrorKindOf(error)
    if (!kind) {
        return error
    }
    const timedOut = isLiquidRenderTimeout(error)
    const detail = timedOut ? ' (template render limit exceeded)' : ''
    const message = `Liquid template in secret input ${key} could not be rendered${detail}`
    const cause = new HogVMException(message, kind)
    const redacted =
        error instanceof HogConfigurationError
            ? new HogConfigurationError(message, { cause })
            : new Error(message, { cause })
    REDACTED_SECRET_LIMIT_TIMEOUT.set(redacted, timedOut)
    REDACTED_SECRET_LIMIT_TIMEOUT.set(cause, timedOut)
    return redacted
}

export const formatLiquidInput = (
    value: unknown,
    globals: HogFunctionInvocationGlobalsWithInputs,
    key?: string,
    budget: LiquidRenderBudget = new LiquidRenderBudget(),
    plainTextKeys?: ReadonlySet<string>
): any => {
    if (value === null || value === undefined) {
        return value
    }

    if (typeof value === 'string') {
        budget.throwIfDeadlinePassed()
        try {
            return LiquidRenderer.renderWithHogFunctionGlobals(value, globals, budget, {
                escapeHtml: !isPlainTextKey(key, plainTextKeys),
            })
        } catch (error) {
            // The renderer's message names the template line the owner has to fix, so it stays as is.
            const message = error instanceof Error ? error.message : String(error)
            const kind = liquidErrorKind(error)
            liquidRenderFailures.inc({ reason: liquidFailureReason(message, kind) })
            const cause = new HogVMException(message, kind)
            if (kind === 'contract') {
                throw new HogConfigurationError(message, { cause })
            }
            throw new Error(message, { cause })
        }
    }

    if (Array.isArray(value)) {
        return value.map((item) => formatLiquidInput(item, globals, key, budget, plainTextKeys))
    }

    if (typeof value === 'object' && value !== null) {
        return Object.fromEntries(
            Object.entries(value).map(([key2, value]) => [
                key2,
                formatLiquidInput(value, globals, key ? `${key}.${key2}` : key2, budget, plainTextKeys),
            ])
        )
    }

    return value
}

/**
 * Finds the app identifier (project_id for Firebase, bundle_id for APNS) from resolved
 * integration inputs. Used to key the $device_push_subscription_<appIdentifier> person property.
 */
export function getAppIdentifierForPush(
    integrationInputs: Record<string, { value: Record<string, any> | Record<string, any>[] | null }>
): string | null {
    for (const input of Object.values(integrationInputs)) {
        const value = input?.value
        if (!value || Array.isArray(value)) {
            continue
        }
        const appId = value.project_id ?? value.bundle_id
        if (typeof appId === 'string' && appId) {
            return appId
        }
    }
    return null
}
