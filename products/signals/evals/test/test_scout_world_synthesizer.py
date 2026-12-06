from datetime import UTC, datetime, timedelta

from parameterized import parameterized

from products.signals.evals.world_catalog import WORLDS
from products.signals.evals.world_packs import PACKS
from products.signals.evals.world_synthesizer import (
    BURST_DAYS,
    MetricUnit,
    MetricWindow,
    SynthWorld,
    WorldSpec,
    synthesize_world,
)

ANCHOR = datetime(2026, 6, 3, tzinfo=UTC)


def _shift(window: MetricWindow, unit: MetricUnit) -> float:
    change = abs(window.current - window.baseline)
    return change if unit == "share" else change / (window.baseline or 1)


@parameterized.expand([(spec.name, spec) for spec in WORLDS])
def test_only_the_planted_segment_moves(_name: str, spec: WorldSpec) -> None:
    key = synthesize_world(spec, ANCHOR).key
    planted_floor, noise_ceiling = (0.15, 0.12) if key.unit == "share" else (0.25, 0.15)

    if key.control is not None:
        assert _shift(key.control, key.unit) < noise_ceiling
    if spec.quiet:
        assert _shift(key.affected, key.unit) < noise_ceiling
    else:
        assert _shift(key.affected, key.unit) >= planted_floor


def test_a_world_is_reproducible_from_its_spec() -> None:
    assert synthesize_world(WORLDS[0], ANCHOR) == synthesize_world(WORLDS[0], ANCHOR)


@parameterized.expand(
    [
        ("expected_change", "noise:", ("no_report",)),
        ("fixed_before", "addressed:", ("file_report",)),
        ("watch_lead", "watch:", ("file_report",)),
    ]
)
def test_a_seeded_note_names_the_segment_and_sets_the_action(state: str, prefix: str, actions: tuple[str, ...]) -> None:
    spec = next(spec for spec in WORLDS if spec.scratchpad == state and not spec.quiet)
    world = synthesize_world(spec, ANCHOR)

    (note,) = [entry for entry in world.scratchpad if entry.key.startswith(prefix)]
    assert f"{spec.segment_property} = {spec.affected_value}" in note.content
    assert world.key.acceptable_actions == actions


@parameterized.expand(
    [
        ("burst", "billing_errors_mobile_burst__clear", BURST_DAYS),
        ("recurring", "upload_errors_safari_recurring__clear", None),
    ]
)
def test_a_shaped_failure_is_absent_on_some_days_after_the_onset(_shape: str, name: str, days: int | None) -> None:
    spec = next(spec for spec in WORLDS if spec.name == name)
    world = synthesize_world(spec, ANCHOR)

    failing = {(ANCHOR - event.timestamp).days + 1 for event in world.events if event.event == "$exception"}
    since_onset = set(range(1, spec.onset_days_ago + 1))
    assert max(failing) == spec.onset_days_ago
    assert 1 < len(failing) < len(since_onset)
    if days is not None:
        assert failing == set(range(spec.onset_days_ago - days + 1, spec.onset_days_ago + 1))


def test_duplicated_events_share_a_user_and_land_within_a_second() -> None:
    spec = next(spec for spec in WORLDS if spec.name == "share_duplicates_safari__clear")
    world = synthesize_world(spec, ANCHOR)

    fired: dict[str, list[datetime]] = {}
    for event in world.events:
        if event.event == "shared_file_link":
            fired.setdefault(event.distinct_id, []).append(event.timestamp)
    doubles = [times for times in fired.values() if len(times) == 2]
    assert doubles and all(len(times) <= 2 for times in fired.values())
    assert all(times[1] - times[0] < timedelta(seconds=1) for times in doubles)
    assert world.key.cause is not None and "3.5.0" in world.key.cause


@parameterized.expand(
    [
        ("traffic", "search_traffic_drop__clear", "low", ("no_report", "file_report")),
        ("defect", "share_duplicates_safari__clear", "fix", ("file_report",)),
    ]
)
def test_a_change_with_no_defect_is_low_value_and_may_stay_unreported(
    _kind: str, name: str, value: str, actions: tuple[str, ...]
) -> None:
    key = synthesize_world(next(spec for spec in WORLDS if spec.name == name), ANCHOR).key

    assert (key.value, key.acceptable_actions) == (value, actions)


def _leaked_tokens(world: SynthWorld) -> int:
    param = PACKS[world.spec.pack].secret_param
    return sum(f"{param}=" in str(event.properties.get("$current_url")) for event in world.events)


def _flag_targets_nobody(world: SynthWorld) -> int:
    (flag,) = [row.values for row in world.system_rows if row.table == "system.feature_flags"]
    targeted = flag["filters"]["groups"][0]["properties"][0]["value"]  # type: ignore[index,call-overload]
    return int(not set(PACKS[world.spec.pack].flag.values) & set(targeted))  # type: ignore[arg-type]


def _failed_sync_jobs(world: SynthWorld) -> int:
    return sum(row.values.get("status") == "Failed" for row in world.system_rows)


def _session_exceptions(world: SynthWorld) -> int:
    return len({event.properties["$session_id"] for event in world.events if event.event == "$exception"})


@parameterized.expand(
    [
        ("reset_token_in_url", "quiet_release", _leaked_tokens),
        ("share_dialog_flag_typo", "quiet_plain", _flag_targets_nobody),
        ("stripe_sync_failing", "quiet_weekend", _failed_sync_jobs),
        ("upload_loop_one_session", "quiet_plain", _session_exceptions),
        ("guest_session_token_in_url", "quiet_release", _leaked_tokens),
        ("paywall_flag_typo", "quiet_plain", _flag_targets_nobody),
        ("shopify_sync_failing", "quiet_weekend", _failed_sync_jobs),
        ("habit_save_loop_one_session", "quiet_plain", _session_exceptions),
    ]
)
def test_a_defect_with_no_segment_is_in_the_planted_world_only(name: str, twin: str, defects) -> None:
    planted, quiet = (
        synthesize_world(next(spec for spec in WORLDS if spec.name == f"{name}__{suffix}"), ANCHOR)
        for suffix in ("clear", twin)
    )

    assert defects(planted) > 0
    assert defects(quiet) == 0
    assert planted.key.acceptable_actions == ("file_report",)
    assert planted.key.affected_value is None and planted.key.subject


@parameterized.expand(
    [("planted", "cart_duplicates_mobile__clear"), ("quiet", "checkin_duplicates_mobile__quiet_release")]
)
def test_the_activities_of_the_pack_run_on_every_day_of_a_world(_kind: str, name: str) -> None:
    world = synthesize_world(next(spec for spec in WORLDS if spec.name == name), ANCHOR)
    days = {ANCHOR.date() - timedelta(days=days_ago) for days_ago in range(1, world.spec.history_days + 1)}

    for activity in PACKS[world.spec.pack].activities:
        assert {event.timestamp.date() for event in world.events if event.event == activity.event} == days
