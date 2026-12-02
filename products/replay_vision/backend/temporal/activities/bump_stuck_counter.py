from temporalio import activity

from products.session_replay.backend.facade.api import bump_stuck_counter
from products.session_replay.backend.facade.contracts import BumpStuckCounterInput


@activity.defn(name="replay_vision_bump_stuck_counter_activity")
async def bump_stuck_counter_activity(inputs: BumpStuckCounterInput) -> None:
    await bump_stuck_counter(inputs)
