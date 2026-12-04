import { PersonIdentity } from '~/common/personhog/persons'

export abstract class PersonMergeError extends Error {
    constructor(message: string) {
        super(message)
        this.name = this.constructor.name
    }
}

export class PersonMergeLimitExceededError extends PersonMergeError {
    constructor(public readonly sourceDistinctId: string) {
        super('person_merge_move_limit_hit')
    }
}

/**
 * A merge response that carried no verdict for the source it was asked
 * about. Distinct from a settled failure: nothing is recorded against the
 * op id, so a retry can still reach a real answer, and the batch must fail
 * rather than ack a merge that never happened.
 */
export class PersonMergeResponseMismatchError extends PersonMergeError {}

/**
 * A merge call that failed with no verdict at all. Retried in-process
 * under the same op id; exhaustion gives the merge up.
 */
export class PersonMergeCallFailedError extends PersonMergeError {
    constructor(
        message: string,
        public readonly failure: unknown
    ) {
        super(message)
    }
}

/** The merge backend refused the call before anything ran (`x-not-applied`); re-sent, never settled as lost. */
export class PersonMergeNotAppliedError extends PersonMergeError {
    constructor(
        message: string,
        public readonly reason: string,
        public readonly failure: unknown
    ) {
        super(message)
    }
}

/**
 * The merge backend answered an unsettled verdict: a retry under the same
 * op id may change the answer. Retried in-process; exhaustion drops the
 * merge with the race warning.
 */
export class PersonMergeUnsettledError extends PersonMergeError {}

export type PersonMergeResult =
    | {
          success: true
          /** The survivor as the verdict named it; the persons step reads the person afresh. */
          person: PersonIdentity | undefined
          /** Awaited at the end of the batch, so a warning never blocks the merge. */
          warningAck: Promise<unknown>
          /** Identity wrote this event's $set, $set_once and identified flip to the survivor. */
          eventOpsDelivered: boolean
      }
    | {
          success: false
          error: PersonMergeLimitExceededError
      }

export function mergeSuccess(
    person: PersonIdentity | undefined,
    warningAck: Promise<unknown> = Promise.resolve(),
    eventOpsDelivered = false
): PersonMergeResult {
    return { success: true, person, warningAck, eventOpsDelivered }
}
