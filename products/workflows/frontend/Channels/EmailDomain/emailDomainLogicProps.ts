import { EmailDomainSetupOrigin } from './emailDomainSetupOrigin'

export interface EmailDomainLogicProps {
    id: string
    origin?: EmailDomainSetupOrigin
}

export const integrationIdOf = (id: string): number | null => (/^\d+$/.test(id) ? Number(id) : null)
