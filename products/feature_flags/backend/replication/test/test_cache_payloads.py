from posthog.test.base import BaseTest

from products.feature_flags.backend.models.feature_flag import FeatureFlag, serialize_feature_flags


class TestReplicationFieldsStayOutOfCaches(BaseTest):
    def test_flags_cache_and_local_evaluation_leave_out_replication_fields(self) -> None:
        source = FeatureFlag.objects.create(team=self.team, key="source", filters={"groups": []})
        replica = FeatureFlag.objects.create(
            team=self.team, key="replica", filters={"groups": []}, replica_of=source, condition_ids=["a"]
        )

        (payload,) = serialize_feature_flags([replica])

        assert not {"replica_of", "replica_of_id", "condition_ids"} & set(payload)
