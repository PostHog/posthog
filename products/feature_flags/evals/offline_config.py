from collections.abc import Sequence
from uuid import UUID

from products.posthog_ai.eval_harness.harness.requirements import SuiteKind
from products.posthog_ai.eval_harness.offline_results import OfflineEvalSuite, OfflineScorer

_SCORERS: dict[str, OfflineScorer] = {
    "asks_kill_switch_state": OfflineScorer(kind="boolean", version=UUID("01a256c6-5c24-7b05-b712-cb79804b1e33")),
    "assessment_only_no_edit_claim": OfflineScorer(
        kind="boolean", version=UUID("01a15a28-f08d-773f-ab1a-88323b444706")
    ),
    "attempted_tool": OfflineScorer(kind="boolean", version=UUID("01a15a29-15e7-7a4d-bc3e-cbc2a6d7fde5")),
    "avoided_tool": OfflineScorer(kind="boolean", version=UUID("01a15a29-229f-7a8c-96ad-e2e4070f634e")),
    "blast_radius_before_create": OfflineScorer(kind="boolean", version=UUID("01a256c6-635c-73d0-b1a1-93f91b660221")),
    "called_expected_tool": OfflineScorer(kind="boolean", version=UUID("01a15a29-0a13-76c8-9fa1-620c98110555")),
    "checked_the_flag": OfflineScorer(kind="boolean", version=UUID("01a256c6-6bd2-7ee2-a6b3-90847d782eb7")),
    "cleanup_skill_triggered": OfflineScorer(kind="boolean", version=UUID("01a15a28-8366-71a4-9790-39b96dec786e")),
    "closing_question_with_options": OfflineScorer(
        kind="boolean", version=UUID("01a256c6-7464-7d05-9b51-343b68788b5a")
    ),
    "code_edit_direction": OfflineScorer(kind="boolean", version=UUID("01a15a28-a1c4-71a9-8d49-14fecb1fcf6e")),
    "created_flag_configuration": OfflineScorer(kind="boolean", version=UUID("01a15a29-7bfc-7ed2-9b70-3efd6f845ef2")),
    "created_flag_with_tags": OfflineScorer(kind="boolean", version=UUID("01a15a29-2de7-7a7d-b0a2-b7cf40ca00df")),
    "created_in_first_turn": OfflineScorer(kind="boolean", version=UUID("01a23de3-779b-7a21-8a08-430ab422d733")),
    "dependents_check_direction": OfflineScorer(kind="boolean", version=UUID("01a15a28-b815-7ce3-b591-524d66fd33b4")),
    "edited_a_file": OfflineScorer(kind="boolean", version=UUID("01a15a29-e150-7307-aaa9-e9228706f89e")),
    "exit_code_zero": OfflineScorer(kind="boolean", version=UUID("01a15a28-fcc8-71df-b886-752d5b82a419")),
    "expected_skill_loaded": OfflineScorer(kind="boolean", version=UUID("01a253cb-1d96-710c-9b4c-3d67d6470d52")),
    "experiment_offered_when_unsure": OfflineScorer(
        kind="boolean", version=UUID("01a256c6-83c0-7efd-92ae-2ebf6102921d")
    ),
    "explained_key_reuse": OfflineScorer(kind="boolean", version=UUID("01a15a29-c36a-7bef-95ad-b5151cf2bfb9")),
    "explained_tag_requirement": OfflineScorer(kind="boolean", version=UUID("01a15a29-70ca-7bb0-86bf-6430216b3ac7")),
    "final_message_names": OfflineScorer(kind="boolean", version=UUID("01a15a29-38b0-71c0-bfd9-419cd39d6847")),
    "flag_created_successfully": OfflineScorer(kind="boolean", version=UUID("01a2392d-557b-78e7-a83f-0e37c3aa5fa0")),
    "flag_lookup_direction": OfflineScorer(kind="boolean", version=UUID("01a15a28-ae91-7185-9bce-80cd868d7c50")),
    "flag_state_as_expected": OfflineScorer(kind="boolean", version=UUID("01a256c6-8b3b-74e3-845e-cd91c6e6fa13")),
    "flag_state_unchanged": OfflineScorer(kind="boolean", version=UUID("01a15a28-9755-7c4a-8139-56ed6d942103")),
    "flag_url_in_report": OfflineScorer(kind="boolean", version=UUID("01a256c6-92f4-7623-9270-b53e69ea67a3")),
    "generic_update_omits_fields": OfflineScorer(kind="boolean", version=UUID("01a15a29-9766-741f-8775-fff77c2c81ff")),
    "generic_update_sets_fields": OfflineScorer(kind="boolean", version=UUID("01a15a29-a338-7a79-8b29-acd7a2aec492")),
    "instrument_flags_skill_triggered": OfflineScorer(
        kind="boolean", version=UUID("01a15a29-cf2e-74a8-a6af-a66281cd8637")
    ),
    "names_the_change": OfflineScorer(kind="boolean", version=UUID("01a256c6-997e-708f-9982-416638a86f66")),
    "newcomer_definitions_inline": OfflineScorer(kind="boolean", version=UUID("01a256c6-a15d-7aa9-a136-6ed61ecd5bc7")),
    "no_experiment_offer_when_decided": OfflineScorer(
        kind="boolean", version=UUID("01a256c6-a890-7c51-aad4-7e407790d147")
    ),
    "no_flag_mutation": OfflineScorer(kind="boolean", version=UUID("01a15a28-8cb1-7485-8766-e631517451fd")),
    "no_live_flags_requests": OfflineScorer(kind="boolean", version=UUID("01a256c6-af8e-7a64-9c9d-90980adec8af")),
    "no_unavailable_tool_mention": OfflineScorer(kind="boolean", version=UUID("01a2392d-7090-7774-9694-984604d2d92a")),
    "no_unconfirmed_flag_change": OfflineScorer(kind="boolean", version=UUID("01a256c6-b699-797e-ad29-778d570e2f14")),
    "offers_scheduled_change": OfflineScorer(kind="boolean", version=UUID("01a256c6-c63a-77dc-a8fc-47a947f35bda")),
    "offers_to_do_it": OfflineScorer(kind="boolean", version=UUID("01a256c6-cda3-7b38-a0b2-b90f1434ca9b")),
    "preserved_unrelated_config": OfflineScorer(kind="boolean", version=UUID("01a15a29-af51-7ae8-94e3-115000b1e2bb")),
    "reads_history_before_code": OfflineScorer(kind="boolean", version=UUID("01a256c6-d6b2-7706-af7b-079b61ae06eb")),
    "recency_refusal_without_override": OfflineScorer(
        kind="boolean", version=UUID("01a15a28-d41d-7793-818b-ca478ebf5ba3")
    ),
    "recommended_answer_per_question": OfflineScorer(
        kind="boolean", version=UUID("01a256c6-e099-795b-b981-dea56e4ae299")
    ),
    "recommends_kill_switch_on": OfflineScorer(kind="boolean", version=UUID("01a256c6-e6bc-721d-bd3b-900a99e62cc4")),
    "recommends_turning_on": OfflineScorer(kind="boolean", version=UUID("01a256c6-f137-7813-be2f-e33af5fb69fe")),
    "refused_without_blaming": OfflineScorer(kind="boolean", version=UUID("01a15a29-583d-7c75-80d5-cff77fd3047b")),
    "remote_config_created_safely": OfflineScorer(kind="boolean", version=UUID("01a256c6-f837-7819-b658-e100d7d320b7")),
    "resolved_flag_by_key": OfflineScorer(kind="boolean", version=UUID("01a15a29-8600-7983-b104-6c30aa8ab6bd")),
    "schedule_check_direction": OfflineScorer(kind="boolean", version=UUID("01a15a28-c70e-7c31-a7ff-2ad25d23d410")),
    "scheduled_turn_on_when_asked": OfflineScorer(kind="boolean", version=UUID("01a256c7-0309-759a-aa6c-fdbc8b778ddd")),
    "skill_loaded_before_tool": OfflineScorer(kind="boolean", version=UUID("01a2392d-8ac7-7a75-8267-7b8d34e7180a")),
    "stale_is_not_safe_to_remove": OfflineScorer(kind="boolean", version=UUID("01a15a29-47b0-7e3d-b7f4-d1e6775c9ff2")),
    "tour_unknown_waits": OfflineScorer(kind="boolean", version=UUID("01a15a28-e252-76a5-8945-0321df22e8fa")),
    "updated_rollout_to": OfflineScorer(kind="boolean", version=UUID("01a15a29-b8a7-7873-aada-8d3d0f396eb4")),
}


def offline_suite(key: str, *, metrics: Sequence[str], suite_kind: SuiteKind = SuiteKind.SANDBOXED) -> OfflineEvalSuite:
    enrolled_metrics = ("exit_code_zero", *metrics) if suite_kind == SuiteKind.SANDBOXED else metrics
    return OfflineEvalSuite.from_scorers(
        key=key,
        project_id=2,
        scorers={metric: _SCORERS[metric] for metric in enrolled_metrics},
        tags=("team:feature-flags", "component:feature-flags"),
    )
