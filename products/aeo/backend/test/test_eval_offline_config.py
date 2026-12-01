import pytest
from unittest.mock import patch

from products.aeo.evals.offline_config import offline_suite
from products.posthog_ai.eval_harness.harness.requirements import SuiteKind
from products.posthog_ai.eval_harness.offline_results import OfflineEvalSettings, OfflineUploadError


@pytest.mark.parametrize("suite_kind", [SuiteKind.SANDBOXED, SuiteKind.ONE_SHOT])
def test_ai_visibility_evals_upload_no_scores_until_their_scorer_versions_are_registered(suite_kind: SuiteKind) -> None:
    suite = offline_suite("aeo/eval_example::eval_example", metrics=["aeo_answer_correctness"], suite_kind=suite_kind)

    with patch.dict("os.environ", {}, clear=True):
        assert OfflineEvalSettings.from_env(suite) is None
    with (
        patch.dict("os.environ", {"POSTHOG_OFFLINE_EVAL_API_KEY": "test-only-token"}, clear=True),
        pytest.raises(OfflineUploadError, match="writing-evals"),
    ):
        OfflineEvalSettings.from_env(suite)
