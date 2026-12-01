import { Fernet } from 'fernet-nodejs'
import { createHmac } from 'node:crypto'

export class EncryptedFields {
    private fernets: Fernet[] = []
    private signingKeys: string[]

    constructor(encryptionSaltKeys: string) {
        const saltKeys = encryptionSaltKeys.split(',').filter((key) => key)
        this.fernets = saltKeys.map((key) => new Fernet(Buffer.from(key, 'utf-8').toString('base64')))
        this.signingKeys = saltKeys
    }

    sign(purpose: string, value: string): string {
        const [primarySignature] = this.signatures(purpose, value)
        return primarySignature
    }

    signatures(purpose: string, value: string): string[] {
        if (!this.signingKeys.length) {
            throw new Error('Encryption keys are not set')
        }
        const message = `${purpose.length}:${purpose}:${value}`
        return this.signingKeys.map((key) => createHmac('sha256', key).update(message).digest('hex'))
    }

    encrypt(value: string): string {
        if (!this.fernets.length) {
            throw new Error('Encryption keys are not set')
        }
        return this.fernets[0].encrypt(value)
    }

    decrypt(value: string, options?: { ignoreDecryptionErrors: boolean }): string | undefined {
        if (!this.fernets.length) {
            throw new Error('Encryption keys are not set')
        }
        let error: Error | undefined
        for (const fernet of this.fernets) {
            try {
                return fernet.decrypt(value)
            } catch (e) {
                error = e
            }
        }

        if (options?.ignoreDecryptionErrors) {
            return value
        }

        throw error
    }

    tryDecrypt(value: string): { ok: true; value: string } | { ok: false } {
        if (!this.fernets.length) {
            throw new Error('Encryption keys are not set')
        }
        for (const fernet of this.fernets) {
            try {
                return { ok: true, value: fernet.decrypt(value) }
            } catch {}
        }
        return { ok: false }
    }

    decryptObject(value: any, options?: { ignoreDecryptionErrors: boolean }): any {
        if (typeof value === 'string') {
            return this.decrypt(value, options)
        }

        if (value === null || value === undefined) {
            return value
        }

        if (Array.isArray(value)) {
            return value.map((item) => this.decryptObject(item, options))
        }

        if (typeof value === 'object') {
            return Object.fromEntries(
                Object.entries(value).map(([key, value]) => [key, this.decryptObject(value, options)])
            )
        }

        return value
    }
}
