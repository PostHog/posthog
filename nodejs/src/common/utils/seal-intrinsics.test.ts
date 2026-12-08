import { spawnSync } from 'child_process'
import path from 'path'

import { parseJSON } from './json-parse'

const modulePath = path.resolve(__dirname, 'seal-intrinsics.ts')

const runInFreshProcess = (env: Record<string, string | undefined>, script: string) => {
    const childEnv: Record<string, string> = {}
    for (const [key, value] of Object.entries(process.env)) {
        if (value !== undefined && key !== 'NODE_ENV' && key !== 'SEAL_INTRINSICS' && key !== 'CLOUD_DEPLOYMENT') {
            childEnv[key] = value
        }
    }
    for (const [key, value] of Object.entries(env)) {
        if (value !== undefined) {
            childEnv[key] = value
        }
    }
    const result = spawnSync(process.execPath, ['--no-warnings', '--input-type=module', '-e', script], {
        env: childEnv,
        encoding: 'utf8',
    })
    return { status: result.status, stdout: result.stdout.trim(), stderr: result.stderr.trim() }
}

describe('seal-intrinsics', () => {
    it('seals standard built-in prototypes and blocks property addition and critical method overrides in a fresh process', () => {
        const script = `
            await import(${JSON.stringify(modulePath)});
            const prototypes = {
                Object: Object.prototype,
                Array: Array.prototype,
                Function: Function.prototype,
                String: String.prototype,
                Number: Number.prototype,
                Boolean: Boolean.prototype,
                RegExp: RegExp.prototype,
                Promise: Promise.prototype,
                Map: Map.prototype,
                Set: Set.prototype,
                Error: Error.prototype,
                Symbol: Symbol.prototype,
            };
            const unsealed = Object.entries(prototypes)
                .filter(([, proto]) => !Object.isSealed(proto))
                .map(([name]) => name);
            const allowedAdditions = [];
            for (const [name, proto] of Object.entries(prototypes)) {
                try {
                    proto.addedKey = 'value';
                    allowedAdditions.push(name);
                } catch (err) {
                    if (!(err instanceof TypeError)) {
                        allowedAdditions.push(name + ':non-typeerror');
                    }
                }
            }
            const requiredLocks = [
                ['Object', Object.prototype, ['isPrototypeOf', 'propertyIsEnumerable', '__defineGetter__', '__defineSetter__', '__lookupGetter__', '__lookupSetter__']],
                ['Function', Function.prototype, ['call', 'apply']],
                ['Array', Array.prototype, ['concat', 'filter', 'forEach', 'includes', 'join', 'map', 'pop', 'push', 'reduce', 'slice', 'splice']],
                ['String', String.prototype, ['includes', 'indexOf', 'match', 'replace', 'replaceAll', 'slice', 'split', 'startsWith', 'toLowerCase', 'trim']],
                ['RegExp', RegExp.prototype, ['test']],
                ['Map', Map.prototype, ['clear', 'delete', 'entries', 'forEach', 'get', 'has', 'keys', 'set', 'values']],
                ['Set', Set.prototype, ['add', 'clear', 'delete', 'entries', 'forEach', 'has', 'keys', 'values']],
                ['Promise', Promise.prototype, ['catch', 'finally']],
            ];
            const unlocked = [];
            for (const [name, proto, keys] of requiredLocks) {
                for (const key of keys) {
                    try {
                        proto[key] = () => 'replaced';
                        unlocked.push(name + '.' + key);
                    } catch (err) {
                        if (!(err instanceof TypeError)) {
                            unlocked.push(name + '.' + key + ':non-typeerror');
                        }
                    }
                }
            }
            const plain = {};
            plain.toString = () => 'custom-object';
            const err = new Error('sample');
            err.toString = () => 'custom-error';
            const list = [1, 2];
            list.toString = () => 'custom-array';
            function SubRegExp(pattern, flags) {
                return Reflect.construct(RegExp, [pattern, flags], SubRegExp);
            }
            SubRegExp.prototype = Object.create(RegExp.prototype);
            SubRegExp.prototype.exec = function customExec(input) {
                return RegExp.prototype.exec.call(this, input);
            };
            function requestFn() {}
            requestFn.bind = () => 'custom-bind';
            const subMatch = new SubRegExp('(?<word>hi)').exec('hi')?.groups?.word;
            process.stdout.write(JSON.stringify({
                unsealed,
                allowedAdditions,
                unlocked,
                compat: [String(plain), String(err), String(list), subMatch, requestFn.bind()],
            }));
        `
        const result = runInFreshProcess({ NODE_ENV: 'production' }, script)
        expect(result.status).toBe(0)
        expect(result.stderr).toBe('')
        expect(parseJSON(result.stdout)).toEqual({
            unsealed: [],
            allowedAdditions: [],
            unlocked: [],
            compat: ['custom-object', 'custom-error', 'custom-array', 'hi', 'custom-bind'],
        })
    })

    it.each([
        ['NODE_ENV=production', { NODE_ENV: 'production', SEAL_INTRINSICS: 'false' }, true],
        ['unset NODE_ENV', { SEAL_INTRINSICS: 'false' }, true],
        ['padded NODE_ENV', { NODE_ENV: ' development ', SEAL_INTRINSICS: 'false' }, true],
        ['padded test NODE_ENV', { NODE_ENV: ' test ', SEAL_INTRINSICS: 'false' }, true],
        [
            'CLOUD_DEPLOYMENT=US with NODE_ENV=development',
            { NODE_ENV: 'development', CLOUD_DEPLOYMENT: 'US', SEAL_INTRINSICS: 'false' },
            true,
        ],
        [
            'CLOUD_DEPLOYMENT=EU with NODE_ENV=test',
            { NODE_ENV: 'test', CLOUD_DEPLOYMENT: 'EU', SEAL_INTRINSICS: 'false' },
            true,
        ],
        [
            'CLOUD_DEPLOYMENT=DEV with NODE_ENV=development',
            { NODE_ENV: 'development', CLOUD_DEPLOYMENT: 'DEV', SEAL_INTRINSICS: 'false' },
            true,
        ],
        [
            'CLOUD_DEPLOYMENT=E2E with NODE_ENV=production',
            { NODE_ENV: 'production', CLOUD_DEPLOYMENT: 'E2E', SEAL_INTRINSICS: 'false' },
            true,
        ],
        [
            'CLOUD_DEPLOYMENT=E2E with NODE_ENV=test',
            { NODE_ENV: 'test', CLOUD_DEPLOYMENT: 'E2E', SEAL_INTRINSICS: 'false' },
            false,
        ],
        ['NODE_ENV=test', { NODE_ENV: 'test', SEAL_INTRINSICS: 'false' }, false],
        ['NODE_ENV=development', { NODE_ENV: 'development', SEAL_INTRINSICS: 'false' }, false],
    ])('sets prototype sealing under %s', (_, env, expectedSealed) => {
        const script = `
            await import(${JSON.stringify(modulePath)});
            const callDescriptor = Object.getOwnPropertyDescriptor(Function.prototype, 'call');
            process.stdout.write(JSON.stringify({
                objectSealed: Object.isSealed(Object.prototype),
                stringSealed: Object.isSealed(String.prototype),
                mapSealed: Object.isSealed(Map.prototype),
                callWritable: callDescriptor?.writable,
            }));
        `
        const result = runInFreshProcess(env, script)
        expect(result.status).toBe(0)
        expect(result.stderr).toBe('')
        expect(parseJSON(result.stdout)).toEqual({
            objectSealed: expectedSealed,
            stringSealed: expectedSealed,
            mapSealed: expectedSealed,
            callWritable: !expectedSealed,
        })
    })
})
