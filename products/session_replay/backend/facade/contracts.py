from posthog.dataclasses import frozen


@frozen
class BumpStuckCounterInput:
    team_id: int
    session_id: str
    # A run whose final failure was a killed worker (heartbeat / start-to-close timeout) quarantines
    # at once: it already took a pod down, and by the next envelope it will take another.
    killed_worker: bool = False
