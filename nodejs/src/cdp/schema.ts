import { z } from 'zod'

export const CdpInternalEventSchema = z.object({
    team_id: z.number(),
    event: z.object({
        uuid: z.string(),
        event: z.string(),
        distinct_id: z.string(),
        properties: z.record(z.string(), z.any()),
        timestamp: z.string(),
        url: z.string().optional().nullable(),
    }),
    person: z
        .object({
            id: z.string(),
            properties: z.record(z.string(), z.any()),
            name: z.string().optional().nullable(),
            url: z.string().optional().nullable(),
        })
        .optional()
        .nullable(),
})

export type CdpInternalEvent = z.infer<typeof CdpInternalEventSchema>

export const CdpDataWarehouseEventSchema = z.object({
    team_id: z.number(),
    table_name: z.string().optional(),
    table_type: z.enum(['source', 'view']).optional(),
    event_id: z.string(),
    properties: z.record(z.string(), z.any()),
})

export type CdpDataWarehouseEvent = z.infer<typeof CdpDataWarehouseEventSchema>
