import dataclasses

from temporalio import activity

from posthog.exceptions_capture import capture_exception
from posthog.models import Team
from posthog.sync import database_sync_to_async_pool
from posthog.temporal.common.logger import get_logger

from products.data_modeling.backend.facade.models import (
    NON_SCHEDULING_EDGES,
    SAVED_QUERY_NODE_TYPES,
    DataModelingJobEngine,
    Edge,
    Node,
    NodeType,
)
from products.data_modeling.backend.logic.unchanged_inputs import skip_candidate_node_ids

from .utils import is_node_suspended

LOGGER = get_logger(__name__)


@dataclasses.dataclass(frozen=False)
class GetDAGStructureInputs:
    """Inputs for retrieving a DAG's structure."""

    team_id: int
    dag_id: str
    # Whether nodes of this run may skip a build over unchanged inputs. Only then are the
    # candidates worked out.
    skip_unchanged_builds: bool = False


# TODO(andrew): make this a property / function on the actual DAG record
# maybe DAG().orchestration_plan() or similar
@dataclasses.dataclass(frozen=False)
class DAG:
    """Structure of a DAG for orchestration.

    Attributes:
        nodes: list of node ids in the dag
        executable_nodes: list of node ids which must be executed in topological order (excludes source tables for example)
        edges: list of tuples of source node id and target node id
        ephemeral_nodes: list of node ids that are ephemeral views (no materialization needed)
    """

    nodes: list[str]
    executable_nodes: list[str]
    edges: list[tuple[str, str]]
    ephemeral_nodes: list[str] = dataclasses.field(default_factory=list)
    suspended_nodes: dict[str, list[str]] = dataclasses.field(default_factory=dict)
    # Nodes whose scheduled build first checks whether anything they read has changed.
    unchanged_skip_candidates: list[str] = dataclasses.field(default_factory=list)


def _unchanged_skip_candidates(team_id: int, dag_id: str) -> list[str]:
    try:
        return skip_candidate_node_ids(Team.objects.get(id=team_id), dag_id)
    except Exception as error:
        # Without candidates every node builds, which is always correct.
        capture_exception(error)
        return []


@database_sync_to_async_pool
def _get_dag_structure_async(team_id: int, dag_id: str, skip_unchanged_builds: bool = False) -> DAG:
    """Retrieve all nodes and edges for a DAG from the database."""
    nodes = Node.objects.filter(team_id=team_id, dag_id=dag_id)
    # a node outlives the query it points at, because deleting one is best-effort while soft-deleting
    # the query is not. running it can only fail, so it must not reach the materialization activity.
    executable_nodes = nodes.filter(type__in=SAVED_QUERY_NODE_TYPES).exclude(saved_query__deleted=True)
    ephemeral_nodes = executable_nodes.filter(type=NodeType.VIEW)
    edges = (
        Edge.objects.prefetch_related("source", "target")
        .filter(team_id=team_id, dag_id=dag_id)
        .exclude(source__type=NodeType.TABLE)
        .exclude(NON_SCHEDULING_EDGES)
    )
    suspended_nodes = {
        engine.value: [str(n.id) for n in executable_nodes if is_node_suspended(n, engine)]
        for engine in DataModelingJobEngine
    }
    # ids are uuid objects by default. primitives are probably better
    return DAG(
        nodes=[str(n.id) for n in nodes],
        executable_nodes=[str(n.id) for n in executable_nodes],
        ephemeral_nodes=[str(n.id) for n in ephemeral_nodes],
        edges=[(str(e.source.id), str(e.target.id)) for e in edges],
        suspended_nodes=suspended_nodes,
        unchanged_skip_candidates=_unchanged_skip_candidates(team_id, dag_id) if skip_unchanged_builds else [],
    )


@activity.defn
async def get_dag_structure_activity(inputs: GetDAGStructureInputs) -> DAG:
    """Retrieve the structure of a DAG for orchestration."""
    logger = LOGGER.bind()
    logger.info("Retrieving DAG structure", team_id=inputs.team_id, dag_id=inputs.dag_id)
    dag_structure = await _get_dag_structure_async(inputs.team_id, inputs.dag_id, inputs.skip_unchanged_builds)
    logger.info(
        "Retrieved DAG structure",
        team_id=inputs.team_id,
        dag_id=inputs.dag_id,
        num_nodes=len(dag_structure.nodes),
        num_executable_nodes=len(dag_structure.executable_nodes),
        num_edges=len(dag_structure.edges),
    )
    return dag_structure
