import { ChildProcess, spawn } from 'child_process'
import { once } from 'events'
import { closeSync, openSync } from 'fs'
import path from 'path'
import { setTimeout as sleep } from 'timers/promises'

import type { Liveness } from '../cards'
import { KILLED_EXIT_WITHIN_MS } from '../duration'
import { nameOf } from './identity'
import { watchLiveness } from './liveness'
import { processState, signal, terminate } from './processes'
import { RoleId, RoleSpec } from './roles'

const EXIT_REPORTED_WITHIN_MS = 2000
const STATE_POLL_MS = 20

const isRunning = (child: ChildProcess): boolean => child.exitCode === null && child.signalCode === null

const EXITED_STATES = [null, 'Z', 'X']

export type RoleExit = RoleId & {
    at: string
    code: number | null
    signal: string | null
    byValve: boolean
    byLiveness?: true
    error?: string
    relaunchedAt?: string
}

export type RoleTermination = {
    signalledAt: string
    killedAt?: string
    exitedAt?: string
    code?: number | null
    signal?: string | null
}

export type Termination = {
    observed(): Promise<boolean>
    release(): Promise<void>
    journal(): { exit: RoleTermination; unobserved?: string }
}

export type SupervisorOptions = {
    command: string
    args: string[]
    cwd: string
    logDir: string
    graceMs: number
    restartBackoffMs: number
    killedExitWithinMs?: number
}

export type Supervisor = {
    start(specs: RoleSpec[], liveness?: Liveness): Promise<void>
    stop(): Promise<void>
    kill(id: RoleId, withinMs: number): Promise<boolean>
    freeze(id: RoleId, withinMs: number): { observed(): Promise<boolean>; release(): Promise<void> }
    terminate(id: RoleId, graceMs: number): Termination
    exits(): RoleExit[]
}

export function createSupervisor(options: SupervisorOptions): Supervisor {
    const killedExitWithinMs = options.killedExitWithinMs ?? KILLED_EXIT_WITHIN_MS
    const children = new Map<string, ChildProcess>()
    const restarts = new Set<NodeJS.Timeout>()
    const recorded: RoleExit[] = []
    const killedByValve = new WeakSet<ChildProcess>()
    const terminatedByValve = new WeakSet<ChildProcess>()
    const killedByLiveness = new WeakSet<ChildProcess>()
    let liveness: Liveness | undefined
    let stopping = false

    const runningChild = (id: RoleId): ChildProcess & { pid: number } => {
        const child = children.get(nameOf(id))
        if (child?.pid === undefined || !isRunning(child) || EXITED_STATES.includes(processState(child.pid))) {
            throw new Error(`${nameOf(id)} is not running`)
        }
        return child as ChildProcess & { pid: number }
    }

    const relaunchLater = (spec: RoleSpec, exit: RoleExit): void => {
        const restart = setTimeout(() => {
            restarts.delete(restart)
            if (!stopping) {
                launch(spec).once('spawn', () => (exit.relaunchedAt = new Date().toISOString()))
            }
        }, options.restartBackoffMs)
        restarts.add(restart)
    }

    const launch = (spec: RoleSpec): ChildProcess => {
        const name = nameOf(spec)
        const log = openSync(path.join(options.logDir, `${name}.log`), 'a')
        const child = spawn(options.command, options.args, {
            cwd: options.cwd,
            env: spec.env,
            detached: true,
            stdio: ['ignore', log, log],
        })
        closeSync(log)
        children.set(name, child)
        const probe =
            liveness &&
            watchLiveness(`http://127.0.0.1:${spec.port}/_health`, liveness, () => {
                if (!stopping && child.pid !== undefined && isRunning(child)) {
                    killedByLiveness.add(child)
                    void terminate({ groups: [child.pid], pids: [] }, options.graceMs)
                }
            })
        child.once('exit', () => probe?.stop())
        child.once('error', () => probe?.stop())
        child.once('error', (error) => {
            if (children.get(name) === child) {
                children.delete(name)
            }
            if (stopping || child.pid !== undefined) {
                return
            }
            const exit: RoleExit = {
                role: spec.role,
                replica: spec.replica,
                at: new Date().toISOString(),
                code: null,
                signal: null,
                byValve: false,
                error: error.message,
            }
            recorded.push(exit)
            relaunchLater(spec, exit)
        })
        child.once('exit', (code, signal) => {
            if (children.get(name) === child) {
                children.delete(name)
            }
            if (stopping) {
                return
            }
            void terminate({ groups: child.pid ? [child.pid] : [], pids: [] }, 0)
            const exit: RoleExit = {
                role: spec.role,
                replica: spec.replica,
                at: new Date().toISOString(),
                code,
                signal,
                byValve: terminatedByValve.has(child) || (killedByValve.has(child) && signal === 'SIGKILL'),
                ...(killedByLiveness.has(child) && { byLiveness: true as const }),
            }
            recorded.push(exit)
            relaunchLater(spec, exit)
        })
        return child
    }

    return {
        async start(specs, livenessOfRoles) {
            stopping = false
            liveness = livenessOfRoles
            await Promise.all(specs.map((spec) => once(launch(spec), 'spawn').catch(() => undefined)))
        },

        async stop() {
            stopping = true
            restarts.forEach(clearTimeout)
            restarts.clear()
            const running = [...children.entries()]
            children.clear()
            const exited = running.filter(([, child]) => isRunning(child)).map(([, child]) => once(child, 'exit'))
            await terminate(
                { groups: running.flatMap(([, child]) => (child.pid ? [child.pid] : [])), pids: [] },
                options.graceMs
            )
            await Promise.race([Promise.all(exited), sleep(EXIT_REPORTED_WITHIN_MS, undefined, { ref: false })])
            const survivors = running.filter(([, child]) => isRunning(child))
            if (survivors.length > 0) {
                throw new Error(
                    `${survivors.map(([role, child]) => `${role} (pid ${child.pid})`).join(', ')} did not exit after SIGKILL; a process stuck in uninterruptible I/O can outlive it. Check them with \`ps -o pid,stat,cmd -p ${survivors.map(([, child]) => child.pid).join(',')}\` and wait for them to exit, then run the scenario again.`
                )
            }
        },

        async kill(id, withinMs) {
            const child = runningChild(id)
            killedByValve.add(child)
            const exited = once(child, 'exit').then(([, signal]) => signal === 'SIGKILL')
            process.kill(-child.pid, 'SIGKILL')
            const gaveUp = new AbortController()
            const outcome = await Promise.race([
                exited,
                sleep(withinMs, false, { signal: gaveUp.signal }).catch(() => false),
            ])
            gaveUp.abort()
            return outcome
        },

        freeze(id, withinMs) {
            const { pid } = runningChild(id)
            process.kill(-pid, 'SIGSTOP')
            return {
                observed: async () => {
                    const deadline = Date.now() + withinMs
                    while (processState(pid) !== 'T') {
                        if (Date.now() > deadline) {
                            return false
                        }
                        await sleep(STATE_POLL_MS)
                    }
                    return true
                },
                release: () => {
                    signal(-pid, 'SIGCONT')
                    return Promise.resolve()
                },
            }
        },

        terminate(id, graceMs) {
            const child = runningChild(id)
            terminatedByValve.add(child)
            const exit: RoleTermination = { signalledAt: new Date().toISOString() }
            const exited = once(child, 'exit').then(([code, signal]) => {
                const exitedAt = new Date()
                Object.assign(exit, { exitedAt: exitedAt.toISOString(), code, signal })
                return exitedAt.getTime()
            })
            process.kill(-child.pid, 'SIGTERM')
            const kill = setTimeout(() => {
                exit.killedAt = new Date().toISOString()
                signal(-child.pid, 'SIGKILL')
            }, graceMs)
            void exited.then(() => clearTimeout(kill))
            return {
                observed: () => Promise.resolve(true),
                release: async () => {
                    const deadline = Date.parse(exit.signalledAt) + graceMs + killedExitWithinMs
                    const exitedInTime = exited.then((exitedAt) => exitedAt <= deadline)
                    if (!(await Promise.race([exitedInTime, sleep(deadline - Date.now(), false, { ref: false })]))) {
                        throw new Error(`${nameOf(id)} did not exit ${killedExitWithinMs / 1000}s after its grace`)
                    }
                },
                journal: () => ({ exit: { ...exit } }),
            }
        },

        exits: () => [...recorded],
    }
}
