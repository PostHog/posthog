import { HogFunctionType } from '../types'

export function resolveHogFunctionInputValue(
    hogFunction: Pick<HogFunctionType, 'inputs' | 'encrypted_inputs'>,
    key: string
): unknown {
    return hogFunction.encrypted_inputs?.[key]?.value ?? hogFunction.inputs?.[key]?.value
}
