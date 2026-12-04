import { PersonMessage } from '~/common/persons/person-message'
import { InternalPerson } from '~/types'

export type CreatePersonResult =
    | {
          readonly success: true
          readonly person: InternalPerson
          readonly messages: PersonMessage[]
          readonly created: true
      }
    | {
          readonly success: true
          readonly person: InternalPerson
          readonly messages: PersonMessage[]
          readonly created: false
      }
    | {
          readonly success: false
          readonly error: 'CreationConflict'
          readonly distinctIds: string[]
          // The person that already holds this (team_id, uuid), when we could read it back.
          // Absent means the holder disappeared between the failed write and the lookup.
          readonly conflictingPerson?: InternalPerson
      }
    | { readonly success: false; readonly error: 'PropertiesSizeViolation'; readonly distinctIds: string[] }
