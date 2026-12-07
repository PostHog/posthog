"""Where the online promotion gate writes its daily record, and the verdicts the record holds.

`inbox_ranking_online_gate` (`online_gate.py`) writes the record and the automatic promotion step of
the serving publish (`dag.py`) reads it. Both import the contract from here, because `online_gate.py`
imports `dag.py`.
"""

import enum

from products.signals.dags.inbox_ranking.common import DATASET_VERSION

ONLINE_GATE_TABLE = "inbox_ranking_online_gate"
ONLINE_GATE_FILE = "gate.json"


class GateVerdict(enum.StrEnum):
    PASS = "pass"
    FAIL = "fail"
    NOT_ENOUGH_EVIDENCE = "not_enough_evidence"


def online_gate_object_key(prefix: str, partition_key: str) -> str:
    return f"{prefix}/{ONLINE_GATE_TABLE}/{DATASET_VERSION}/dt={partition_key}/{ONLINE_GATE_FILE}"
