from temporalio import activity

from posthog.sync import database_sync_to_async

from ...logic.join_probe import ProbeSource, ProbeSummary, probe_source, sources_to_probe


@activity.defn(name="data-catalog-join-probe-list-sources")
async def list_sources_to_probe() -> list[ProbeSource]:
    return await database_sync_to_async(sources_to_probe, thread_sensitive=False)()


@activity.defn(name="data-catalog-join-probe-source")
async def probe_join_candidates(input: ProbeSource) -> ProbeSummary:
    return await database_sync_to_async(probe_source, thread_sensitive=False)(input.team_id, input.source_id)
