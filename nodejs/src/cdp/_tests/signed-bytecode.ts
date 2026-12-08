import { BytecodeScope, BytecodeSource, SignedBytecode, signBytecode } from '~/cdp/utils/hog-bytecode-signature'
import { defaultConfig } from '~/common/config/config'

// The test environment's default key, which Django's test settings share.
export const TEST_SIGNING_KEY = defaultConfig.HOG_BYTECODE_SIGNING_KEYS.split(',')[0]

/** Bytecode with a valid signature, the way Django stores it. */
export function signedForTest(
    bytecode: unknown,
    scope: BytecodeScope = 1,
    source: BytecodeSource = 'hog_function'
): SignedBytecode {
    return { scope, bytecode, signature: signBytecode(scope, bytecode, TEST_SIGNING_KEY), source }
}

/** The fields a function's code runs from, signed for the team. */
export function signedFunctionForTest(
    bytecode: unknown,
    teamId = 1
): { id: string; team_id: number; bytecode: any; bytecode_sig: string } {
    return {
        id: 'test-function',
        team_id: teamId,
        bytecode,
        bytecode_sig: signBytecode(teamId, bytecode, TEST_SIGNING_KEY),
    }
}
