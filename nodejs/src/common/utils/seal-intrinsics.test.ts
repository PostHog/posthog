import { spawnSync } from 'child_process'
import { DateTime } from 'luxon'
import path from 'path'

import { calculateUpdate } from '~/ingestion/common/groups/group-update'
import { extractEventOps, projectEventOps } from '~/ingestion/common/persons/person-update'
import { PluginEvent } from '~/plugin-scaffold'
import { InternalPerson } from '~/types'

import { parseJSON } from './json-parse'
import './seal-intrinsics'
import { cloneObject } from './utils'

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
            const instanceOverrides = {};
            const plainWithLocked = Object.assign({}, {
                isPrototypeOf: 'v1',
                propertyIsEnumerable: 'v2',
                __defineGetter__: 'v3',
                __defineSetter__: 'v4',
                __lookupGetter__: 'v5',
                __lookupSetter__: 'v6',
            });
            instanceOverrides.plain = plainWithLocked.isPrototypeOf === 'v1' && plainWithLocked.__lookupSetter__ === 'v6';
            const arrayWithLocked = Object.assign([1, 2], { map: 1 });
            instanceOverrides.array = arrayWithLocked.map === 1 && [1, 2].map((x) => x * 2).join(',') === '2,4';
            const fnWithLocked = function sample() {};
            fnWithLocked.call = 'custom-call';
            instanceOverrides.fn = fnWithLocked.call === 'custom-call' && typeof Function.prototype.call === 'function';
            const mapWithLocked = new Map([['a', 1]]);
            mapWithLocked.get = () => 99;
            instanceOverrides.map = mapWithLocked.get('a') === 99 && new Map([['a', 1]]).get('a') === 1;
            const setWithLocked = new Set(['a']);
            setWithLocked.has = () => false;
            instanceOverrides.set = setWithLocked.has('a') === false && new Set(['a']).has('a') === true;
            const regexWithLocked = /a/;
            regexWithLocked.test = () => false;
            instanceOverrides.regex = regexWithLocked.test('a') === false && /a/.test('a') === true;
            const promiseWithLocked = Promise.resolve(1);
            promiseWithLocked.catch = () => 'custom-catch';
            instanceOverrides.promise = promiseWithLocked.catch() === 'custom-catch' && typeof Promise.prototype.catch === 'function';
            const blockedIndirect = [];
            for (const [label, fn] of [
                ['dunder-proto', () => { ({}).__proto__.isPrototypeOf = () => true; }],
                ['defineProperty', () => { Object.defineProperty(Object.prototype, 'isPrototypeOf', { value: 1 }); }],
                ['delete', () => { delete Object.prototype.isPrototypeOf; }],
                ['proxy', () => { new Proxy(Object.prototype, {}).isPrototypeOf = () => true; }],
                ['frozen-instance', () => { Object.freeze({}).isPrototypeOf = 'x'; }],
                ['primitive-receiver', () => { 'abc'.slice = () => 'x'; }],
            ]) {
                try {
                    fn();
                    blockedIndirect.push(label + ':allowed');
                } catch (err) {
                    if (!(err instanceof TypeError)) {
                        blockedIndirect.push(label + ':non-typeerror');
                    }
                }
            }
            const { createRequire } = await import('module');
            const req = createRequire(${JSON.stringify(modulePath)});
            const storageModule = req('@google-cloud/storage');
            const entModule = req(req.resolve('ent', { paths: [req.resolve('@google-cloud/storage')] }));
            const intrinsicCompat = {
                regExpUnsealed: !Object.isSealed(RegExp.prototype),
                stringIsDataDescriptor: 'value' in Object.getOwnPropertyDescriptor(String.prototype, 'replace'),
                getterHasOriginalValue: Object.getOwnPropertyDescriptor(Array.prototype, 'map').get.originalValue === Array.prototype.map,
                gcsLoaded: typeof storageModule.Storage === 'function',
                entDecoded: entModule.decode('a&amp;b') === 'a&b',
            };
            process.stdout.write(JSON.stringify({
                unsealed,
                allowedAdditions,
                unlocked,
                compat: [String(plain), String(err), String(list), subMatch, requestFn.bind()],
                instanceOverrides,
                intrinsicCompat,
                blockedIndirect,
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
            instanceOverrides: {
                plain: true,
                array: true,
                fn: true,
                map: true,
                set: true,
                regex: true,
                promise: true,
            },
            intrinsicCompat: {
                regExpUnsealed: true,
                stringIsDataDescriptor: true,
                getterHasOriginalValue: true,
                gcsLoaded: true,
                entDecoded: true,
            },
            blockedIndirect: [],
        })
    })

    it('allows person and group property updates whose keys match locked Object.prototype methods', () => {
        expect(Object.isSealed(Object.prototype)).toBe(true)
        const lockedObjectKeys = [
            'isPrototypeOf',
            'propertyIsEnumerable',
            '__defineGetter__',
            '__defineSetter__',
            '__lookupGetter__',
            '__lookupSetter__',
        ]
        const incoming = Object.fromEntries(lockedObjectKeys.map((key) => [key, `value-${key}`]))
        const event: PluginEvent = {
            distinct_id: 'user-1',
            ip: null,
            site_url: 'https://example.com',
            team_id: 1,
            now: '2026-12-08T12:00:00.000Z',
            event: 'custom_event',
            uuid: '00000000-0000-0000-0000-000000000001',
            properties: {
                $set: incoming,
            },
        }
        const ops = extractEventOps(event)
        const person: InternalPerson = {
            id: '1',
            team_id: 1,
            uuid: '00000000-0000-0000-0000-000000000002',
            properties: {},
            is_user_id: 0,
            is_identified: false,
            created_at: DateTime.fromISO('2026-12-08T11:00:00.000Z', { zone: 'utc' }),
            version: 0,
            last_seen_at: null,
        }

        const projected = projectEventOps(ops, person)
        const recloned = cloneObject(projected)
        const groupUpdate = calculateUpdate({}, incoming)
        const groupRepeat = calculateUpdate(groupUpdate.properties, { isPrototypeOf: 'updated' })

        for (const key of lockedObjectKeys) {
            expect(projected.properties[key]).toBe(`value-${key}`)
            expect(recloned.properties[key]).toBe(`value-${key}`)
            expect(groupUpdate.properties[key]).toBe(`value-${key}`)
            expect(typeof (Object.prototype as Record<string, unknown>)[key]).toBe('function')
        }
        expect(groupUpdate.updated).toBe(true)
        expect(groupRepeat.properties.isPrototypeOf).toBe('updated')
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
            const originalCall = Function.prototype.call;
            let callBlocked = false;
            try {
                Function.prototype.call = () => 'replaced';
            } catch (err) {
                callBlocked = err instanceof TypeError;
            } finally {
                if (!callBlocked) {
                    Function.prototype.call = originalCall;
                }
            }
            process.stdout.write(JSON.stringify({
                objectSealed: Object.isSealed(Object.prototype),
                stringSealed: Object.isSealed(String.prototype),
                mapSealed: Object.isSealed(Map.prototype),
                callBlocked,
            }));
        `
        const result = runInFreshProcess(env, script)
        expect(result.status).toBe(0)
        expect(result.stderr).toBe('')
        expect(parseJSON(result.stdout)).toEqual({
            objectSealed: expectedSealed,
            stringSealed: expectedSealed,
            mapSealed: expectedSealed,
            callBlocked: expectedSealed,
        })
    })
})
