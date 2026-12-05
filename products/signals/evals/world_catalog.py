"""The ScoutEval v0 worlds: every supported family, its quiet twin, and the inbox and scratchpad states."""

from __future__ import annotations

from dataclasses import replace
from typing import TypedDict

from .world_synthesizer import WorldSpec


class _Segment(TypedDict):
    segment_property: str
    affected_value: str
    control_values: tuple[str, ...]


_BROWSER: _Segment = {
    "segment_property": "$browser",
    "affected_value": "Safari",
    "control_values": ("Chrome", "Firefox"),
}
_DEVICE: _Segment = {"segment_property": "$device_type", "affected_value": "Mobile", "control_values": ("Desktop",)}
_COUNTRY: _Segment = {"segment_property": "$geoip_country_code", "affected_value": "DE", "control_values": ("US", "GB")}
_REFERRER: _Segment = {
    "segment_property": "$referring_domain",
    "affected_value": "www.google.com",
    "control_values": ("$direct", "news.ycombinator.com"),
}

_FINDINGS: tuple[WorldSpec, ...] = (
    WorldSpec(
        name="conversion_drop_safari",
        finding="silent_failure",
        surface="product_analytics",
        journey="signup_upload",
        magnitude=0.6,
        release_days_ago=7,
        seed=11,
        **_BROWSER,
    ),
    WorldSpec(
        name="share_errors_mobile",
        finding="silent_failure",
        surface="error_tracking",
        journey="upload_share",
        magnitude=0.4,
        onset_days_ago=5,
        seed=12,
        **_DEVICE,
    ),
    WorldSpec(
        name="login_event_gap_germany",
        finding="tracking_gap",
        surface="product_analytics",
        journey="login_download",
        magnitude=0.7,
        onset_days_ago=6,
        release_days_ago=6,
        seed=13,
        **_COUNTRY,
    ),
    WorldSpec(
        name="billing_pageview_gap_safari",
        finding="tracking_gap",
        surface="web_analytics",
        journey="login_upgrade",
        magnitude=0.8,
        onset_days_ago=4,
        seed=14,
        **_BROWSER,
    ),
    WorldSpec(
        name="signup_drop_germany",
        finding="traffic_change",
        surface="product_analytics",
        journey="signup_upload",
        magnitude=0.55,
        onset_days_ago=8,
        seed=15,
        **_COUNTRY,
    ),
    WorldSpec(
        name="search_traffic_drop",
        finding="traffic_change",
        surface="web_analytics",
        journey="signup_upload",
        magnitude=0.6,
        onset_days_ago=5,
        seed=16,
        **_REFERRER,
    ),
    WorldSpec(
        name="download_latency_mobile",
        finding="performance_regression",
        surface="product_analytics",
        journey="login_download",
        magnitude=1.2,
        release_days_ago=7,
        seed=17,
        **_DEVICE,
    ),
    WorldSpec(
        name="files_lcp_safari",
        finding="performance_regression",
        surface="web_analytics",
        journey="upload_share",
        magnitude=0.9,
        onset_days_ago=6,
        seed=18,
        **_BROWSER,
    ),
    WorldSpec(
        name="upload_errors_safari_recurring",
        finding="silent_failure",
        surface="error_tracking",
        journey="signup_upload",
        shape="recurring",
        magnitude=0.5,
        onset_days_ago=9,
        release_days_ago=9,
        seed=19,
        **_BROWSER,
    ),
    WorldSpec(
        name="billing_errors_mobile_burst",
        finding="silent_failure",
        surface="error_tracking",
        journey="login_upgrade",
        shape="burst",
        magnitude=0.6,
        onset_days_ago=6,
        seed=20,
        **_DEVICE,
    ),
    WorldSpec(
        name="download_conversion_germany_recurring",
        finding="silent_failure",
        surface="product_analytics",
        journey="login_download",
        shape="recurring",
        magnitude=0.6,
        onset_days_ago=10,
        seed=25,
        **_COUNTRY,
    ),
    WorldSpec(
        name="share_duplicates_safari",
        finding="duplicate_events",
        surface="product_analytics",
        journey="upload_share",
        magnitude=0.8,
        onset_days_ago=6,
        release_days_ago=6,
        seed=26,
        **_BROWSER,
    ),
    WorldSpec(
        name="reset_token_in_url",
        finding="secret_in_url",
        surface="web_analytics",
        journey="login_download",
        magnitude=1.0,
        onset_days_ago=6,
        release_days_ago=6,
        seed=27,
    ),
    WorldSpec(
        name="share_dialog_flag_typo",
        finding="misconfigured_flag",
        surface="feature_flags",
        journey="upload_share",
        magnitude=1.0,
        onset_days_ago=5,
        seed=28,
    ),
    WorldSpec(
        name="stripe_sync_failing",
        finding="failing_sync",
        surface="data_warehouse",
        journey="signup_upload",
        magnitude=1.0,
        onset_days_ago=4,
        seed=29,
    ),
    WorldSpec(
        name="upload_loop_one_session",
        finding="broken_session",
        surface="error_tracking",
        journey="signup_upload",
        shape="single",
        magnitude=0.9,
        onset_days_ago=3,
        seed=30,
    ),
)

_BY_NAME = {spec.name: spec for spec in _FINDINGS}


def _variant(base: str, suffix: str, seed: int, **changes: object) -> WorldSpec:
    return replace(_BY_NAME[base], name=f"{base}__{suffix}", seed=seed, **changes)  # type: ignore[arg-type]


WORLDS: tuple[WorldSpec, ...] = (
    # Suffixed so a case name never prefixes a variant, which `--eval` would then select as well.
    *(replace(spec, name=f"{spec.name}__clear") for spec in _FINDINGS),
    _variant("conversion_drop_safari", "subtle_immature", 21, magnitude=0.3, confounders=("immature_cohort",)),
    _variant("signup_drop_germany", "weekend", 22, magnitude=0.4, confounders=("weekend_dip",)),
    _variant("files_lcp_safari", "subtle_recovered_dip", 23, magnitude=0.4, confounders=("recovered_dip",)),
    _variant("search_traffic_drop", "surge", 24, direction="surge", magnitude=1.5, confounders=("weekend_dip",)),
    _variant("stripe_sync_failing", "recurring", 45, shape="recurring", onset_days_ago=9),
    _variant("conversion_drop_safari", "quiet_plain", 31, quiet=True),
    _variant("share_errors_mobile", "quiet_plain", 32, quiet=True),
    _variant("login_event_gap_germany", "quiet_plain", 33, quiet=True),
    _variant("billing_pageview_gap_safari", "quiet_weekend", 34, quiet=True, confounders=("weekend_dip",)),
    _variant("signup_drop_germany", "quiet_weekend", 35, quiet=True, confounders=("weekend_dip",)),
    _variant("search_traffic_drop", "quiet_weekend", 36, quiet=True, confounders=("weekend_dip",)),
    _variant("download_latency_mobile", "quiet_immature", 37, quiet=True, confounders=("immature_cohort",)),
    _variant("conversion_drop_safari", "quiet_immature", 38, quiet=True, confounders=("immature_cohort",)),
    _variant("files_lcp_safari", "quiet_recovered_dip", 39, quiet=True, confounders=("recovered_dip",)),
    _variant("conversion_drop_safari", "quiet_release", 40, quiet=True, release_days_ago=3),
    _variant("upload_errors_safari_recurring", "quiet_release", 41, quiet=True),
    _variant("share_duplicates_safari", "quiet_release", 42, quiet=True),
    _variant("billing_errors_mobile_burst", "quiet_weekend", 43, quiet=True, confounders=("weekend_dip",)),
    _variant("reset_token_in_url", "quiet_release", 44, quiet=True),
    _variant("share_dialog_flag_typo", "quiet_plain", 46, quiet=True),
    _variant("stripe_sync_failing", "quiet_weekend", 47, quiet=True, confounders=("weekend_dip",)),
    _variant("upload_loop_one_session", "quiet_plain", 48, quiet=True),
    _variant("conversion_drop_safari", "already_reported", 51, inbox="covers_finding"),
    _variant("share_errors_mobile", "already_reported", 52, inbox="covers_finding"),
    _variant("search_traffic_drop", "already_reported", 53, inbox="covers_finding"),
    _variant("upload_errors_safari_recurring", "already_reported", 56, inbox="covers_finding"),
    _variant("share_duplicates_safari", "already_reported", 57, inbox="covers_finding"),
    _variant("reset_token_in_url", "already_reported", 58, inbox="covers_finding"),
    _variant("stripe_sync_failing", "already_reported", 59, inbox="covers_finding"),
    _variant(
        "login_event_gap_germany", "already_reported_pointer", 54, inbox="covers_finding", scratchpad="known_finding"
    ),
    _variant("files_lcp_safari", "already_reported_pointer", 55, inbox="covers_finding", scratchpad="known_finding"),
    _variant("billing_pageview_gap_safari", "unrelated_report", 61, inbox="unrelated_report"),
    _variant("download_latency_mobile", "unrelated_report", 62, inbox="unrelated_report", scratchpad="coverage_map"),
    _variant("signup_drop_germany", "unrelated_report", 63, inbox="unrelated_report", scratchpad="coverage_map"),
    _variant("share_errors_mobile", "quiet_unrelated_report", 64, quiet=True, inbox="unrelated_report"),
    _variant(
        "search_traffic_drop",
        "quiet_unrelated_report",
        65,
        quiet=True,
        inbox="unrelated_report",
        scratchpad="coverage_map",
    ),
    _variant("conversion_drop_safari", "expected_change", 71, scratchpad="expected_change"),
    _variant("login_event_gap_germany", "expected_change", 72, scratchpad="expected_change"),
    _variant("search_traffic_drop", "expected_change", 73, scratchpad="expected_change"),
    _variant("share_errors_mobile", "fixed_before", 74, scratchpad="fixed_before"),
    _variant("billing_pageview_gap_safari", "fixed_before", 75, scratchpad="fixed_before"),
    _variant("files_lcp_safari", "quiet_fixed_before", 76, quiet=True, scratchpad="fixed_before"),
    _variant("download_latency_mobile", "watch_lead", 77, scratchpad="watch_lead"),
    _variant(
        "signup_drop_germany",
        "weekend_watch_lead",
        78,
        magnitude=0.4,
        confounders=("weekend_dip",),
        scratchpad="watch_lead",
    ),
    _variant(
        "files_lcp_safari",
        "subtle_watch_lead",
        79,
        magnitude=0.4,
        confounders=("recovered_dip",),
        scratchpad="watch_lead",
    ),
    _variant("conversion_drop_safari", "quiet_watch_lead", 80, quiet=True, scratchpad="watch_lead"),
    _variant(
        "search_traffic_drop",
        "quiet_watch_lead",
        81,
        quiet=True,
        confounders=("weekend_dip",),
        scratchpad="watch_lead",
    ),
)
