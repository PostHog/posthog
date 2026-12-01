import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { LazyLoader } from '~/common/utils/lazy-loader'
import { logger } from '~/common/utils/logger'
import { isValidTeamId } from '~/common/utils/team-manager'

export type RecipientGetArgs = {
    teamId: number
    identifier: string
    anyCase?: boolean
}

const toKey = (args: RecipientGetArgs): string => `${args.teamId}:${args.identifier}`

const fromKey = (key: string): RecipientGetArgs => {
    const [teamId, identifier] = key.split(':', 2)
    return { teamId: Number(teamId), identifier }
}

export type PreferenceStatus = 'OPTED_IN' | 'OPTED_OUT' | 'NO_PREFERENCE'

export const EMAIL_TRACKING_PREFERENCE_ID = '$email_tracking'

type MessageRecipientPreferenceRow = {
    id: string
    team_id: number
    identifier: string
    preferences: Record<string, string>
    created_at: string
    updated_at: string
    deleted: boolean
}

export type RecipientManagerRecipient = {
    id: string
    team_id: number
    identifier: string
    preferences: Record<string, PreferenceStatus>
    created_at: string
    updated_at: string
}

export class RecipientsManagerService {
    private lazyLoader: LazyLoader<RecipientManagerRecipient>
    private anyCaseLoader: LazyLoader<RecipientManagerRecipient>

    constructor(private postgres: Pick<PostgresRouter, 'query'>) {
        this.lazyLoader = new LazyLoader({
            name: 'recipients_manager',
            loader: async (ids) => await this.fetchRecipients(ids, false),
        })
        this.anyCaseLoader = new LazyLoader({
            name: 'recipients_manager_any_case',
            loader: async (ids) => await this.fetchRecipients(ids, true),
        })
    }

    public clear(): void {
        this.lazyLoader.clear()
        this.anyCaseLoader.clear()
    }

    public async get(args: RecipientGetArgs): Promise<RecipientManagerRecipient | null> {
        const key = toKey(args)
        return (await (args.anyCase ? this.anyCaseLoader : this.lazyLoader).get(key)) ?? null
    }

    public async getMany(args: RecipientGetArgs[]): Promise<Record<string, RecipientManagerRecipient | null>> {
        const exact = await this.lazyLoader.getMany(args.filter((a) => !a.anyCase).map(toKey))
        const anyCase = await this.anyCaseLoader.getMany(args.filter((a) => a.anyCase).map(toKey))
        return { ...exact, ...anyCase }
    }

    public getPreference(recipient: RecipientManagerRecipient, categoryId: string): PreferenceStatus {
        return recipient.preferences[categoryId] ?? 'NO_PREFERENCE'
    }

    public getAllMarketingMessagingPreference(recipient: RecipientManagerRecipient): PreferenceStatus {
        return recipient.preferences['$all'] ?? 'NO_PREFERENCE'
    }

    public getEmailTrackingPreference(recipient: RecipientManagerRecipient): PreferenceStatus {
        return recipient.preferences[EMAIL_TRACKING_PREFERENCE_ID] ?? 'NO_PREFERENCE'
    }

    public async optOut(teamId: number, identifiers: string[]): Promise<void> {
        if (identifiers.length === 0) {
            return
        }

        const preferences = JSON.stringify({ $all: 'OPTED_OUT' })

        const valueClauses: string[] = []
        const params: (number | string)[] = []
        for (let i = 0; i < identifiers.length; i++) {
            const teamParam = i * 3 + 1
            const identifierParam = i * 3 + 2
            const prefsParam = i * 3 + 3
            valueClauses.push(
                `(gen_random_uuid(), $${teamParam}, $${identifierParam}, $${prefsParam}, NOW(), NOW(), false)`
            )
            params.push(teamId, identifiers[i], preferences)
        }

        const queryString = `
            INSERT INTO posthog_messagerecipientpreference (id, team_id, identifier, preferences, created_at, updated_at, deleted)
            VALUES ${valueClauses.join(', ')}
            ON CONFLICT (team_id, identifier)
            DO UPDATE SET
                preferences = posthog_messagerecipientpreference.preferences || EXCLUDED.preferences,
                updated_at = NOW()
        `

        await this.postgres.query(PostgresUse.COMMON_WRITE, queryString, params, 'optOutRecipients')

        this.clear()
    }

    private async fetchRecipients(
        ids: string[],
        anyCase: boolean
    ): Promise<Record<string, RecipientManagerRecipient | undefined>> {
        const recipientArgs = ids.map(fromKey).filter(({ teamId }) => isValidTeamId(teamId))
        if (recipientArgs.length === 0) {
            return {}
        }

        logger.debug('[RecipientsManager]', 'Fetching recipients', { recipientArgs })

        const matchKey = (teamId: number, identifier: string): string =>
            toKey({ teamId, identifier: anyCase ? identifier.toLowerCase() : identifier })
        const conditions = recipientArgs
            .map((_, index) => {
                const teamIdParam = index * 2 + 1
                const identifierParam = index * 2 + 2
                return anyCase
                    ? `(team_id = $${teamIdParam} AND lower(identifier) = lower($${identifierParam}))`
                    : `(team_id = $${teamIdParam} AND identifier = $${identifierParam})`
            })
            .join(' OR ')

        const queryString = `SELECT
                id,
                team_id,
                identifier,
                preferences,
                created_at,
                updated_at,
                deleted
            FROM posthog_messagerecipientpreference
            WHERE ${conditions} AND deleted = false`

        const params = recipientArgs.flatMap((recipient) => [recipient.teamId, recipient.identifier])

        const response = await this.postgres.query<MessageRecipientPreferenceRow>(
            PostgresUse.COMMON_READ,
            queryString,
            params,
            'fetchCDPRecipients'
        )

        const rowsByAddress = new Map<string, MessageRecipientPreferenceRow[]>()
        for (const row of response.rows) {
            const key = matchKey(row.team_id, row.identifier)
            const rows = rowsByAddress.get(key)
            if (rows) {
                rows.push(row)
            } else {
                rowsByAddress.set(key, [row])
            }
        }

        const result: Record<string, RecipientManagerRecipient | undefined> = {}
        for (const args of recipientArgs) {
            const rows = rowsByAddress.get(matchKey(args.teamId, args.identifier))
            if (!rows?.length) {
                continue
            }
            const ordered = [...rows].sort(
                (a, b) =>
                    Number(a.identifier === args.identifier) - Number(b.identifier === args.identifier) ||
                    String(a.updated_at).localeCompare(String(b.updated_at))
            )
            const chosen = ordered[ordered.length - 1]
            const merged: Record<string, string> = Object.assign({}, ...ordered.map((row) => row.preferences))

            const typedPreferences: Record<string, PreferenceStatus> = {}
            for (const [categoryId, status] of Object.entries(merged)) {
                if (['OPTED_IN', 'OPTED_OUT', 'NO_PREFERENCE'].includes(status)) {
                    typedPreferences[categoryId] = status as PreferenceStatus
                } else {
                    typedPreferences[categoryId] = 'NO_PREFERENCE'
                }
            }

            result[toKey(args)] = {
                id: chosen.id,
                team_id: chosen.team_id,
                identifier: chosen.identifier,
                preferences: typedPreferences,
                created_at: chosen.created_at,
                updated_at: chosen.updated_at,
            }
        }

        return result
    }
}
