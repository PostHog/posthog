export class PoolSlots {
    private free: number
    private readonly waiters: (() => void)[] = []

    constructor(size: number) {
        this.free = size
    }

    acquire(waitMs: number): Promise<(() => void) | null> {
        if (this.free > 0) {
            this.free--
            return Promise.resolve(this.releaser())
        }
        return new Promise((resolve) => {
            const grant = (): void => {
                clearTimeout(timer)
                resolve(this.releaser())
            }
            const timer = setTimeout(() => {
                this.waiters.splice(this.waiters.indexOf(grant), 1)
                resolve(null)
            }, waitMs)
            this.waiters.push(grant)
        })
    }

    private releaser(): () => void {
        let released = false
        return () => {
            if (released) {
                return
            }
            released = true
            const next = this.waiters.shift()
            if (next) {
                next()
            } else {
                this.free++
            }
        }
    }
}
