import { spawnSync } from 'child_process'
import { DateTime } from 'luxon'
import path from 'path'

import { calculateUpdate } from '~/ingestion/common/groups/group-update'
import { extractEventOps, projectEventOps } from '~/ingestion/common/persons/person-update'
import { PluginEvent } from '~/plugin-scaffold'
import { InternalPerson } from '~/types'

import { parseJSON } from './json-parse'
import { cloneObject } from './utils'

const modulePath = path.resolve(__dirname, 'seal-intrinsics.ts')

const ensureSealedInTestProcess = (): void => {
    const previous = process.env.SEAL_INTRINSICS
    delete process.env.SEAL_INTRINSICS
    try {
        jest.isolateModules(() => {
            require('./seal-intrinsics')
        })
    } finally {
        if (previous !== undefined) {
            process.env.SEAL_INTRINSICS = previous
        }
    }
}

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
    it('blocks property addition on sealed built-in prototypes', () => {
        const result = runInFreshProcess(
            { NODE_ENV: 'production' },
            `
            await import(${JSON.stringify(modulePath)});
            const prototypes = {
                Object: Object.prototype,
                Array: Array.prototype,
                Function: Function.prototype,
                String: String.prototype,
                Number: Number.prototype,
                Boolean: Boolean.prototype,
                Promise: Promise.prototype,
                Error: Error.prototype,
                Symbol: Symbol.prototype,
            };
            const failures = [];
            for (const [name, proto] of Object.entries(prototypes)) {
                try {
                    proto.addedKey = 'value';
                    failures.push(name + ':added');
                } catch (err) {
                    if (!(err instanceof TypeError)) {
                        failures.push(name + ':non-typeerror');
                    }
                }
            }
            process.stdout.write(JSON.stringify({ failures }));
            `
        )
        expect(result.status).toBe(0)
        expect(result.stderr).toBe('')
        expect(parseJSON(result.stdout)).toEqual({ failures: [] })
    })

    it('rejects direct and indirect overwrites of locked prototype methods', () => {
        const result = runInFreshProcess(
            { NODE_ENV: 'production' },
            `
            await import(${JSON.stringify(modulePath)});
            const requiredLocks = [
                ['Object', Object.prototype, ['hasOwnProperty', 'isPrototypeOf', 'propertyIsEnumerable', 'toString', 'valueOf', '__defineGetter__', '__defineSetter__', '__lookupGetter__', '__lookupSetter__']],
                ['Function', Function.prototype, ['call', 'apply', 'bind']],
                ['Array', Array.prototype, ['concat', 'filter', 'includes', 'join', 'map', 'pop', 'push', 'reduce', 'slice', 'splice']],
                ['String', String.prototype, ['includes', 'indexOf', 'match', 'replace', 'replaceAll', 'slice', 'split', 'startsWith', 'toLowerCase', 'trim']],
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
            const indirectFailures = [];
            for (const [label, fn] of [
                ['dunder-proto', () => { ({}).__proto__.hasOwnProperty = () => true; }],
                ['defineProperty', () => { Object.defineProperty(Object.prototype, 'isPrototypeOf', { value: 1 }); }],
                ['delete', () => { delete Object.prototype.isPrototypeOf; }],
                ['proxy', () => { new Proxy(Object.prototype, {}).toString = () => 'x'; }],
                ['frozen-instance', () => { Object.freeze({}).isPrototypeOf = 'x'; }],
                ['primitive-data-receiver', () => { 'abc'.slice = () => 'x'; }],
                ['primitive-accessor-receiver', () => { 'abc'.toString = () => 'x'; }],
            ]) {
                try {
                    fn();
                    indirectFailures.push(label);
                } catch (err) {
                    if (!(err instanceof TypeError)) {
                        indirectFailures.push(label + ':non-typeerror');
                    }
                }
            }
            process.stdout.write(JSON.stringify({ unlocked, indirectFailures }));
            `
        )
        expect(result.status).toBe(0)
        expect(result.stderr).toBe('')
        expect(parseJSON(result.stdout)).toEqual({ unlocked: [], indirectFailures: [] })
    })

    it('preserves own-property overrides on instances without affecting built-in prototypes', () => {
        const result = runInFreshProcess(
            { NODE_ENV: 'production' },
            `
            await import(${JSON.stringify(modulePath)});
            const plain = Object.assign({}, {
                hasOwnProperty: 'custom-has',
                isPrototypeOf: 'custom-proto',
                propertyIsEnumerable: 'custom-enum',
                toString: () => 'custom-object',
                valueOf: () => 42,
                __defineGetter__: 'v1',
                __defineSetter__: 'v2',
                __lookupGetter__: 'v3',
                __lookupSetter__: 'v4',
            });
            const err = new Error('sample');
            err.toString = () => 'custom-error';
            const list = Object.assign([1, 2], { map: 1, toString: () => 'custom-array' });
            function requestFn() {}
            requestFn.call = 'custom-call';
            requestFn.bind = () => 'custom-bind';
            const promise = Promise.resolve(1);
            promise.catch = () => 'custom-catch';
            process.stdout.write(JSON.stringify({
                plainStr: String(plain),
                plainVal: Number(plain),
                plainHas: plain.hasOwnProperty,
                plainLookup: plain.__lookupSetter__,
                errStr: String(err),
                listStr: String(list),
                listMap: list.map,
                otherMap: [1, 2].map((x) => x * 2).join(','),
                fnCall: requestFn.call,
                fnBind: requestFn.bind(),
                promiseCatch: promise.catch(),
            }));
            `
        )
        expect(result.status).toBe(0)
        expect(result.stderr).toBe('')
        expect(parseJSON(result.stdout)).toEqual({
            plainStr: 'custom-object',
            plainVal: 42,
            plainHas: 'custom-has',
            plainLookup: 'v4',
            errStr: 'custom-error',
            listStr: 'custom-array',
            listMap: 1,
            otherMap: '2,4',
            fnCall: 'custom-call',
            fnBind: 'custom-bind',
            promiseCatch: 'custom-catch',
        })
    })

    it('preserves RegExp subclass exec dispatch after sealing', () => {
        const result = runInFreshProcess(
            { NODE_ENV: 'production' },
            `
            await import(${JSON.stringify(modulePath)});
            function SubRegExp(pattern, flags) {
                return Reflect.construct(RegExp, [pattern, flags], SubRegExp);
            }
            SubRegExp.prototype = Object.create(RegExp.prototype);
            SubRegExp.prototype.exec = function customExec(input) {
                return RegExp.prototype.exec.call(this, input);
            };
            process.stdout.write(JSON.stringify({
                subMatch: new SubRegExp('(?<word>hi)').exec('hi')?.groups?.word,
            }));
            `
        )
        expect(result.status).toBe(0)
        expect(result.stderr).toBe('')
        expect(parseJSON(result.stdout)).toEqual({ subMatch: 'hi' })
    })

    it('loads @google-cloud/storage cleanly after sealing', () => {
        const result = runInFreshProcess(
            { NODE_ENV: 'production' },
            `
            await import(${JSON.stringify(modulePath)});
            const { createRequire } = await import('module');
            const req = createRequire(${JSON.stringify(modulePath)});
            const { Storage } = req('@google-cloud/storage');
            const client = new Storage({ projectId: 'test-project' });
            process.stdout.write(JSON.stringify({
                bucketName: client.bucket('sample-bucket').name,
            }));
            `
        )
        expect(result.status).toBe(0)
        expect(result.stderr).toBe('')
        expect(parseJSON(result.stdout)).toEqual({ bucketName: 'sample-bucket' })
    })

    it('decodes HTML entities via @google-cloud/storage dependency ent after sealing', () => {
        const result = runInFreshProcess(
            { NODE_ENV: 'production' },
            `
            await import(${JSON.stringify(modulePath)});
            const { createRequire } = await import('module');
            const req = createRequire(${JSON.stringify(modulePath)});
            const storageReq = createRequire(req.resolve('@google-cloud/storage'));
            const entModule = storageReq('ent');
            process.stdout.write(JSON.stringify({
                decoded: entModule.decode('a&amp;b&lt;c&gt;'),
            }));
            `
        )
        expect(result.status).toBe(0)
        expect(result.stderr).toBe('')
        expect(parseJSON(result.stdout)).toEqual({ decoded: 'a&b<c>' })
    })

    it('parses nested query strings via express dependency chain that uses get-intrinsic after sealing', () => {
        const result = runInFreshProcess(
            { NODE_ENV: 'production' },
            `
            await import(${JSON.stringify(modulePath)});
            const { createRequire } = await import('module');
            const req = createRequire(${JSON.stringify(modulePath)});
            const expressReq = createRequire(req.resolve('express'));
            const qs = expressReq('qs');
            process.stdout.write(JSON.stringify({
                parsed: qs.parse('a[b]=1&list[0]=x&list[1]=y'),
            }));
            `
        )
        expect(result.status).toBe(0)
        expect(result.stderr).toBe('')
        expect(parseJSON(result.stdout)).toEqual({ parsed: { a: { b: '1' }, list: ['x', 'y'] } })
    })

    describe('ingestion property updates with locked Object.prototype keys', () => {
        const lockedObjectKeys = [
            'hasOwnProperty',
            'isPrototypeOf',
            'propertyIsEnumerable',
            'toString',
            'valueOf',
            '__defineGetter__',
            '__defineSetter__',
            '__lookupGetter__',
            '__lookupSetter__',
        ]

        beforeAll(() => {
            ensureSealedInTestProcess()
        })

        it('projects person properties whose keys match locked Object.prototype methods', () => {
            const incoming = Object.fromEntries(lockedObjectKeys.map((k) => [k, `val-${k}`]))
            const event: PluginEvent = {
                distinct_id: 'user-1',
                ip: null,
                site_url: 'https://example.com',
                team_id: 1,
                now: '2026-12-08T12:00:00.000Z',
                event: 'custom_event',
                uuid: '00000000-0000-0000-0000-000000000001',
                properties: { $set: incoming },
            }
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
            const projected = projectEventOps(extractEventOps(event), person)
            for (const key of lockedObjectKeys) {
                expect(projected.properties[key]).toBe(`val-${key}`)
            }
        })

        it('clones objects whose keys match locked Object.prototype methods', () => {
            const source = { properties: Object.fromEntries(lockedObjectKeys.map((k) => [k, `cloned-${k}`])) }
            const cloned = cloneObject(source)
            for (const key of lockedObjectKeys) {
                expect(cloned.properties[key]).toBe(`cloned-${key}`)
            }
        })

        it('updates group properties whose keys match locked Object.prototype methods', () => {
            const incoming = Object.fromEntries(lockedObjectKeys.map((k) => [k, `group-${k}`]))
            const first = calculateUpdate({}, incoming)
            const repeat = calculateUpdate(first.properties, { isPrototypeOf: 'updated' })
            expect(first.updated).toBe(true)
            for (const key of lockedObjectKeys) {
                expect(first.properties[key]).toBe(`group-${key}`)
            }
            expect(repeat.properties.isPrototypeOf).toBe('updated')
        })
    })

    it.each([
        ['default production', { NODE_ENV: 'production' }, true],
        ['default test', { NODE_ENV: 'test' }, true],
        ['opt-out in production', { NODE_ENV: 'production', SEAL_INTRINSICS: 'false' }, false],
        [
            'opt-out with CLOUD_DEPLOYMENT=US',
            { NODE_ENV: 'production', CLOUD_DEPLOYMENT: 'US', SEAL_INTRINSICS: 'false' },
            false,
        ],
        ['opt-out in test', { NODE_ENV: 'test', SEAL_INTRINSICS: 'false' }, false],
        ['opt-out in development', { NODE_ENV: 'development', SEAL_INTRINSICS: 'false' }, false],
    ])('honors SEAL_INTRINSICS=false under %s', (_, env, expectedBlocked) => {
        const result = runInFreshProcess(
            env,
            `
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
            let addBlocked = false;
            try {
                Object.prototype.__sealProbe__ = 1;
                delete Object.prototype.__sealProbe__;
            } catch (err) {
                addBlocked = err instanceof TypeError;
            }
            process.stdout.write(JSON.stringify({ callBlocked, addBlocked }));
            `
        )
        expect(result.status).toBe(0)
        expect(result.stderr).toBe('')
        expect(parseJSON(result.stdout)).toEqual({ callBlocked: expectedBlocked, addBlocked: expectedBlocked })
    })
})
