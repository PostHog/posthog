"""Canonical, documentation-sourced descriptions for CAST AI endpoints and columns.

Sourced from the official CAST AI API reference (https://api.cast.ai/v1/spec). Keyed by the
resource names in `settings.py` `CASTAI_ENDPOINTS`, which match the `ExternalDataSchema.name` of
a synced CAST AI table. Columns absent here fall back to LLM enrichment.
"""

from products.warehouse_sources.sources.sdk import CanonicalDescriptions

# Cost fields shared by both the cluster-level and per-workload cost breakdowns.
_COST_BREAKDOWN_COLUMNS = {
    "costOnDemand": "Average hourly cost of on-demand instances for the given time bucket.",
    "costSpot": "Average hourly cost of spot instances for the given time bucket.",
    "costSpotFallback": "Average hourly cost of spot-fallback instances for the given time bucket.",
    "cpuCountOnDemand": "Average number of CPUs on on-demand instances for the given time bucket.",
    "cpuCountSpot": "Average number of CPUs on spot instances for the given time bucket.",
    "cpuCountSpotFallback": "Average number of CPUs on spot-fallback instances for the given time bucket.",
    "cpuCostOnDemand": "Average hourly CPU cost of on-demand instances for the given time bucket.",
    "cpuCostSpot": "Average hourly CPU cost of spot instances for the given time bucket.",
    "cpuCostSpotFallback": "Average hourly CPU cost of spot-fallback instances for the given time bucket.",
    "ramCostOnDemand": "Average hourly RAM cost of on-demand instances for the given time bucket.",
    "ramCostSpot": "Average hourly RAM cost of spot instances for the given time bucket.",
    "ramCostSpotFallback": "Average hourly RAM cost of spot-fallback instances for the given time bucket.",
    "ramGibOnDemand": "Average number of RAM GiB on on-demand instances for the given time bucket.",
    "ramGibSpot": "Average number of RAM GiB on spot instances for the given time bucket.",
    "ramGibSpotFallback": "Average number of RAM GiB on spot-fallback instances for the given time bucket.",
    "gpuCostOnDemand": "Average hourly GPU cost of on-demand instances for the given time bucket.",
    "gpuCostSpot": "Average hourly GPU cost of spot instances for the given time bucket.",
    "gpuCostSpotFallback": "Average hourly GPU cost of spot-fallback instances for the given time bucket.",
    "gpuCountOnDemand": "Average number of GPUs on on-demand instances for the given time bucket.",
    "gpuCountSpot": "Average number of GPUs on spot instances for the given time bucket.",
    "gpuCountSpotFallback": "Average number of GPUs on spot-fallback instances for the given time bucket.",
    "storageGib": "Average number of provisioned storage GiB for the given time bucket.",
    "storageCost": "Average hourly storage cost for the given time bucket.",
}

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "clusters": {
        "description": "A Kubernetes cluster connected to CAST AI for cost monitoring and optimization.",
        "docs_url": "https://docs.cast.ai/docs/cluster-management",
        "columns": {
            "id": "Unique identifier of the cluster.",
            "name": "Name of the cluster.",
            "organizationId": "Identifier of the CAST AI organization the cluster belongs to.",
            "credentialsId": "Identifier of the cloud credentials used to manage the cluster.",
            "createdAt": "Time at which the cluster was registered with CAST AI.",
            "region": "Cloud provider region the cluster runs in.",
            "status": "Onboarding/connection status of the cluster (e.g. ready, disconnected).",
            "agentSnapshotReceivedAt": "Time the CAST AI agent last reported cluster state.",
            "agentStatus": "Health status of the CAST AI agent running in the cluster.",
            "providerType": "Cloud provider the cluster runs on (e.g. eks, gke, aks).",
            "deletedAt": "Time at which the cluster was disconnected/deleted, if applicable.",
            "kubernetesVersion": "Version of Kubernetes the cluster is running.",
            "managedBy": "How the cluster's nodes are managed (e.g. CAST AI, Karpenter).",
        },
    },
    "cluster_cost_reports": {
        "description": (
            "Historical compute cost for a cluster, bucketed by time interval and broken down "
            "by on-demand, spot, and spot-fallback instance cost."
        ),
        "docs_url": "https://docs.cast.ai/docs/cost-reports",
        "columns": {
            "cluster_id": "Identifier of the cluster this cost entry belongs to.",
            "timestamp": "Start of the time bucket this cost entry covers.",
            "totalCpuCostOnDemand": "Total on-demand CPU cost for the time bucket.",
            "totalRamCostOnDemand": "Total on-demand RAM cost for the time bucket.",
            "totalGpuCostOnDemand": "Total on-demand GPU cost for the time bucket.",
            "totalStorageCost": "Total storage cost for the time bucket.",
            **_COST_BREAKDOWN_COLUMNS,
        },
    },
    "cluster_savings_history": {
        "description": (
            "Historical comparison of a cluster's real cost against CAST AI's estimated optimal "
            "cost under different optimization strategies, used to track realized and available savings."
        ),
        "docs_url": "https://docs.cast.ai/docs/cost-reports",
        "columns": {
            "cluster_id": "Identifier of the cluster this savings entry belongs to.",
            "createdAt": "Time this savings snapshot was recorded.",
            "current": "Cluster's actual cost as currently configured.",
            "optimizedSpotInstances": "Estimated cost if fully optimized using spot instances.",
            "optimizedLayman": "Estimated cost under CAST AI's balanced (non-spot) optimization strategy.",
            "optimizedSpotOnly": "Estimated cost under a spot-only optimization strategy.",
        },
    },
    "cluster_savings_reports": {
        "description": (
            "Realized savings for a cluster, bucketed by time interval and split into savings "
            "from downscaling and savings from spot instances."
        ),
        "docs_url": "https://docs.cast.ai/docs/cost-reports",
        "columns": {
            "cluster_id": "Identifier of the cluster this savings entry belongs to.",
            "timestamp": "Start of the time bucket this savings entry covers.",
            "downscalingSavings": "Savings from downscaling the cluster in the time bucket.",
            "spotSavings": "Savings from running on spot instances in the time bucket.",
        },
    },
    "workload_cost_reports": {
        "description": (
            "Compute cost of each workload in a cluster over the sync's report window, with "
            "daily cost metrics, workload labels, and a cost summary."
        ),
        "docs_url": "https://docs.cast.ai/docs/cost-reports",
        "columns": {
            "cluster_id": "Identifier of the cluster the workload runs in.",
            "workloadName": "Name of the workload.",
            "workloadType": "Type of the workload (e.g. Deployment, StatefulSet).",
            "namespace": "Kubernetes namespace the workload is in.",
            "costMetrics": "Daily cost, resource, and pod count metrics of the workload.",
            "labels": "Labels of the workload, as name/value pairs.",
            "summary": "Total and average cost of the workload over the report window.",
        },
    },
    "workload_efficiency_reports": {
        "description": (
            "Requested, used, and wasted CPU and memory of each workload in a cluster over the "
            "sync's report window, with the cost impact of the waste."
        ),
        "docs_url": "https://docs.cast.ai/docs/cost-reports",
        "columns": {
            "cluster_id": "Identifier of the cluster the workload runs in.",
            "workloadName": "Name of the workload.",
            "workloadType": "Type of the workload (e.g. Deployment, StatefulSet).",
            "namespace": "Kubernetes namespace the workload is in.",
            "requests": "CPU and memory GiB the workload requests.",
            "usage": "CPU and memory GiB the workload uses.",
            "waste": "CPU and memory GiB the workload requests but does not use.",
            "costImpact": "Cost of the wasted resources, by on-demand, spot, and spot-fallback lifecycle.",
            "totalCostImpact": "Total cost impact of the workload. Sum of cost impacts by lifecycle.",
        },
    },
    "workload_data_transfer_costs": {
        "description": (
            "Network data transfer bytes and cost of each workload in a cluster over the sync's "
            "report window, split by traffic type (internet, inter-region, inter-zone, intra-zone, cloud API)."
        ),
        "docs_url": "https://docs.cast.ai/docs/cost-reports",
        "columns": {
            "cluster_id": "Identifier of the cluster the workload runs in.",
            "workloadName": "Name of the workload.",
            "workloadType": "Type of the workload (e.g. Deployment, StatefulSet).",
            "namespace": "Kubernetes namespace the workload is in.",
            "egressMetrics": "Daily egress bytes and cost of the workload, by traffic type.",
            "ingressMetrics": "Daily ingress bytes and cost of the workload, by traffic type.",
            "totalCost": "Total data transfer cost of the workload over the report window.",
            "totalBytes": "Total bytes the workload transferred over the report window.",
        },
    },
    "cluster_nodes": {
        "description": "Nodes (virtual machines) in each cluster connected to CAST AI, with instance type and capacity.",
        "docs_url": "https://api.cast.ai/v1/spec/#/ExternalClusterAPI/ExternalClusterAPI_ListNodes",
        "columns": {
            "cluster_id": "Identifier of the cluster the node belongs to.",
            "id": "CAST AI identifier of the node.",
            "name": "Kubernetes name of the node.",
            "cloud": "Cloud provider the node runs on.",
            "role": "Role of the node in the cluster (master or worker).",
            "instanceType": "Cloud provider instance type of the node.",
            "instanceId": "Cloud provider identifier of the instance.",
            "zone": "Availability zone the node runs in.",
            "state": "Provisioning state of the node.",
            "spotConfig": "Whether the node is a spot instance, and its spot price on AWS.",
            "resources": "CPU, memory, and bandwidth capacity, allocatable amount, and requests of the node.",
            "unschedulable": "Whether new pods cannot be scheduled on the node.",
            "createdAt": "Time at which the node was created in the cloud infrastructure.",
            "joinedAt": "Time at which the node joined the Kubernetes cluster.",
            "addedBy": "Who or what added the node to the cluster.",
            "nodeInfo": "Operating system, architecture, and Kubernetes component versions of the node.",
            "labels": "Kubernetes labels of the node.",
            "taints": "Kubernetes taints of the node.",
        },
    },
    "cluster_resource_usage": {
        "description": (
            "CPU, RAM, GPU, and storage provisioned, requested, and used in a cluster, bucketed by time interval."
        ),
        "docs_url": "https://api.cast.ai/v1/spec/#/ClusterReportAPI/ClusterReportAPI_GetClusterResourceUsage",
        "columns": {
            "cluster_id": "Identifier of the cluster.",
            "timestamp": "Start of the time bucket.",
            "cpuProvisioned": "CPU cores provisioned.",
            "ramProvisioned": "RAM GiB provisioned.",
            "cpuRequested": "CPU cores requested.",
            "ramRequested": "RAM GiB requested.",
            "cpuUsed": "CPU cores used.",
            "ramUsed": "RAM GiB used.",
            "gpuAllocatable": "Allocatable GPUs.",
            "gpuRequested": "Requested GPUs.",
            "gpuUsed": "Utilized GPUs.",
            "gpuMemoryUsed": "Utilized GPU memory.",
            "storageProvisioned": "Storage GiB provisioned.",
            "storageRequested": "Storage GiB claimed in PVCs that a workload accesses.",
            "storageClaimed": "Storage GiB claimed in PVCs.",
        },
    },
    "workload_event_metrics": {
        "description": (
            "Count of Kubernetes workload events (for example OOM kills) in a cluster, by event type and time bucket."
        ),
        "docs_url": "https://api.cast.ai/v1/spec/#/WorkloadReportAPI/WorkloadReportAPI_GetClusterWorkloadEventMetrics",
        "columns": {
            "cluster_id": "Identifier of the cluster.",
            "eventType": "Kubernetes reason string of the event (for example OOMKilled).",
            "timestamp": "Start of the aggregation bucket.",
            "eventCount": "Number of events in the bucket.",
            "byContainer": "Event counts in the bucket, by container.",
            "byWorkload": "Event counts in the bucket, by workload.",
        },
    },
    "platform_usage_details": {
        "description": "Daily usage of each CAST AI platform feature, by cluster or organization.",
        "docs_url": "https://api.cast.ai/v1/spec/#/BillingAPI/BillingAPI_GetPlatformUsageDetail",
        "columns": {
            "feature": "Identifier of the CAST AI feature.",
            "displayName": "Readable name of the feature.",
            "unit": "Unit of the usage measurement.",
            "entityType": "Type of the entity that used the feature (cluster or organization).",
            "entityId": "Identifier of the cluster or organization.",
            "entityName": "Name of the cluster or organization.",
            "day": "Day of the usage (YYYY-MM-DD).",
            "usage": "Usage of the feature by the entity on that day.",
        },
    },
    "audit_events": {
        "description": (
            "Audit trail of user actions and automated changes across the CAST AI organization, such as autoscaler "
            "actions, policy changes and node events. CAST AI keeps audit events for 90 days."
        ),
        "docs_url": "https://api.cast.ai/v1/spec/#/AuditV2API/AuditV2API_ListAuditEvents",
        "columns": {
            "eventId": "Unique identifier of the event.",
            "requestId": "Identifier of the request that triggered the event.",
            "correlationId": "Identifier that links related events.",
            "tenantId": "Identifier of the organization or enterprise.",
            "tenantName": "Name of the organization that owns the event.",
            "occurredAt": "When the action happened.",
            "ingestedAt": "When CAST AI recorded the event.",
            "sourceService": "Service that emitted the event.",
            "sourceVersion": "Version of the service that emitted the event.",
            "eventDomain": "Top-level category code of the event (for example autoscaler).",
            "eventDomainText": "Display name of the event category.",
            "eventResource": "Entity type within the domain (for example cluster or policy).",
            "eventResourceText": "Display name of the entity type.",
            "eventAction": "Action that happened (for example paused or executed).",
            "eventActionText": "Display name of the action.",
            "eventSeverity": "Numeric severity level of the event.",
            "eventSeverityText": "Severity level as text (for example info or error).",
            "description": "Readable summary of the event.",
            "actor": "User or system that performed the action.",
            "resource": "Resource that the action changed.",
            "labels": "Key-value labels of the event.",
            "clusterId": "Identifier of the cluster, if the event belongs to one.",
            "correlatedEventCount": "Number of events that share the correlation identifier.",
            "product": "Product that emitted the event.",
        },
    },
}
