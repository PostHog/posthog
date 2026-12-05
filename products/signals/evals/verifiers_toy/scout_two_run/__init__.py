"""Two runs of the scout on one world, a few days apart, each with a fresh context.

`--env.id scout-two-run` over the `scout-toy` taskset. The first run sees the world up to three days after the
onset. The second sees all of it, plus what the first left: its reports in the inbox, its row in
`system.scout_runs` and its scratchpad. Nothing else carries over, so the notes are the scout's only memory.
The second trace's `outcome` reward covers both runs. `finalize` copies it to both traces as `episode_reward`.
"""

import verifiers.v1 as vf
from scout_toy.taskset import system_prompt


class ScoutTwoRunEnvConfig(vf.EnvConfig):
    agent: vf.AgentConfig = vf.AgentConfig()


class ScoutTwoRunEnv(vf.Env[ScoutTwoRunEnvConfig]):
    async def run(self, task: vf.Task, agents: vf.Agents) -> None:
        early = task.data.first_run_now
        first_task = type(task)(
            task.data.model_copy(update={"now": early, "system_prompt": system_prompt(early)}), task.config
        )
        first = await agents.agent.run(first_task)
        prior = {
            "at": early.replace("T", " ")[:19] + ".000000",
            "reports": list(first.state.reports),
            "edits": list(first.state.edits),
            "memory": first.state.memory,
            "summary": first.last_reply,
        }
        await agents.agent.run(type(task)(task.data.model_copy(update={"prior": prior}), task.config))

    async def finalize(self, task: vf.Task, episode: vf.Episode) -> None:
        first, second = episode.traces
        affected = task.data.affected_value.lower()
        notes = first.state.memory or []
        written = set(first.state.memory_writes)
        named = any(affected in str(n["content"]).lower() for n in notes if n["key"] in written)
        for run, trace in enumerate(episode.traces, start=1):
            trace.record_metric("run", float(run))
            trace.record_metric("episode_reward", second.reward)
            trace.record_metric("first_run_note_names_segment", float(named))
            trace.record_metric("first_run_filed", float(bool(first.state.reports)))


__all__ = ["ScoutTwoRunEnv", "ScoutTwoRunEnvConfig"]
