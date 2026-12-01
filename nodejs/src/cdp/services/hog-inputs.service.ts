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
import { throwIfDeadlinePassed } from '../utils/deadline'
import { EncryptedFields } from '../utils/encryption-utils'
import {
    HogConfigurationError,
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
    constructor(
        private integrationManager: IntegrationManagerService,
        private recipientTokensService: RecipientTokensService | undefined,
        private encryptedFields: EncryptedFields
    ) {}

    public async buildInputs(
        hogFunction: HogFunctionType,
        globals: HogFunctionInvocationGlobals,
        additionalInputs?: Record<string, any>,
        preferencesTokenSource?: PreferencesTokenSource,
        signal?: AbortSignal,
        { recipientIdentifier = (email: string) => email }: BuildInputsOptions = {}
    ): Promise<Record<string, any>> {
        const newGlobals: HogFunctionInvocationGlobalsWithInputs = {
            ...globals,
            inputs: {},
        }
        const ownInputs: HogFunctionType['inputs'] = {
            ...hogFunction.inputs,
            ...hogFunction.encrypted_inputs,
            ...additionalInputs,
        }
        const inputs: HogFunctionType['inputs'] = {
            ...ownInputs,
            ...(await this.loadIntegrationInputs(hogFunction, newGlobals, { throwIfMissingIn: ownInputs })),
        }

        const liquidBudget = new LiquidRenderBudget(signal)

        const schemaTypes: Record<string, string> = {}
        for (const schema of hogFunction.inputs_schema ?? []) {
            schemaTypes[schema.key] = schema.type
        }

        const _formatInput = async (input: CyclotronInputType, key: string): Promise<any> => {
            throwIfDeadlinePassed(signal)
            const templating = input.templating ?? 'hog'

            if (templating === 'liquid') {
                let value = input.value
                if (EMAIL_INPUT_TYPES.includes(schemaTypes[key]) && value?.design !== undefined) {
                    const { design: _design, ...rest } = value
                    value = rest
                }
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
                    throw error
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

        const emailInputSchema = hogFunction.inputs_schema?.find((input) => EMAIL_INPUT_TYPES.includes(input.type))
        const emailInput = hogFunction.inputs?.[emailInputSchema?.key ?? '']

        if (emailInputSchema && emailInput) {
            if (!this.recipientTokensService) {
                throw new Error('HogInputsService was constructed without messaging preference URL support')
            }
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

    private resolveIntegration(
        integration: IntegrationType | null | undefined,
        teamId: HogFunctionType['team_id'],
        decryptFailed = false
    ): Record<string, any> | null {
        if (!integration || integration.team_id !== teamId) {
            return null
        }
        if (integration.kind === 'posthog') {
            return null
        }
        if (isWarehouseSourceIntegration(integration)) {
            return null
        }
        if (decryptFailed) {
            return markServerResolvedIntegration({ $integration_id: integration.id, ...integration.config })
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

    public async resolveIntegrationRefs(
        hogFunction: HogFunctionType,
        inputs: Record<string, any>
    ): Promise<Record<string, any>> {
        const configuredIds = configuredIntegrationIds(hogFunction)
        const refEntries = Object.entries(inputs).filter(
            ([key, value]) =>
                configuredIds.has(key) &&
                (isIntegrationRef(value) || (Array.isArray(value) && value.some(isIntegrationRef)))
        )
        if (refEntries.length === 0) {
            return inputs
        }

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

        const resolveRef = (key: string, value: unknown): unknown => {
            if (!isIntegrationRef(value)) {
                return value
            }
            const resolved = isTrustedRef(key, value)
                ? this.resolveIntegration(integrations[value[INTEGRATION_REF_KEY]], hogFunction.team_id)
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
                ? value.map((item) => resolveRef(key, item))
                : resolveRef(key, value)
        }
        return resolvedInputs
    }

    public async loadIntegrationInputs(
        hogFunction: HogFunctionType,
        newGlobals?: HogFunctionInvocationGlobalsWithInputs,
        options?: { throwIfMissingIn?: HogFunctionType['inputs'] }
    ): Promise<Record<string, { value: Record<string, any> | Record<string, any>[] | null }>> {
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

        const resolveIntegration = (id: number): Record<string, any> | null =>
            this.resolveIntegration(integrations[id], hogFunction.team_id, (decryptFailures[id]?.length ?? 0) > 0)

        Object.entries(singleInputsToLoad).forEach(([key, id]) => {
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
            returnInputs[key] = { value: resolveIntegration(id) }
        })

        Object.entries(multiInputsToLoad).forEach(([key, ids]) => {
            const usedValue = options?.throwIfMissingIn?.[key]?.value
            const usedIds = Array.isArray(usedValue) ? usedValue : []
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
            returnInputs[key] = { value: ids.map(resolveIntegration).filter((v) => v !== null) }
        })

        if (newGlobals) {
            const pushSubscriptionInputs = this.resolvePushSubscriptionInputs(hogFunction, returnInputs, newGlobals)
            Object.assign(returnInputs, pushSubscriptionInputs)
        }

        return returnInputs
    }
}

const allInputSchemas = (hogFunction: HogFunctionType): NonNullable<HogFunctionType['inputs_schema']> => [
    ...(hogFunction.inputs_schema ?? []),
    ...(hogFunction.mappings?.flatMap((m) => m.inputs_schema ?? []) ?? []),
]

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
    if (bytecode === null || bytecode === undefined) {
        return bytecode
    }

    if (Array.isArray(bytecode) && (bytecode[0] === '_h' || bytecode[0] === '_H')) {
        const { execResult: result, error } = await execHog(bytecode, { globals }, signal)
        if (!result || error) {
            throw error ?? result?.error
        }
        if (!result?.finished) {
            const message: string = result?.error?.message ?? ''
            const detail = message.startsWith('Global variable not found') ? `: ${message}` : ''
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

for (const reason of [...LIQUID_LIMIT_REASONS.map(([, reason]) => reason), 'data', 'contract']) {
    liquidRenderFailures.inc({ reason }, 0)
}

const liquidFailureReason = (message: string, kind: HogVMErrorKind): string =>
    LIQUID_LIMIT_REASONS.find(([text]) => message.includes(text))?.[1] ?? kind

export const isLiquidRenderTimeout = (error: unknown): boolean =>
    error instanceof Error && isHogLimitError(error) && liquidFailureReason(error.message, 'limit') === 'time'

const liquidErrorKind = (error: unknown): HogVMErrorKind => {
    const { name, message } = error instanceof Error ? error : { name: '', message: String(error) }
    if (message.includes('limit exceeded')) {
        return 'limit'
    }
    if (name === 'RenderError' && !message.includes('is not supported')) {
        return 'data'
    }
    return 'contract'
}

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
            const message = error instanceof Error ? error.message : String(error)
            const kind = liquidErrorKind(error)
            liquidRenderFailures.inc({ reason: liquidFailureReason(message, kind) })
            throw new Error(message, { cause: new HogVMException(message, kind) })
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
