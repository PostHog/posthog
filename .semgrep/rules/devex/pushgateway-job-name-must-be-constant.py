# Test cases for pushgateway-job-name-must-be-constant.
# ruff: noqa
import prometheus_client
from prometheus_client import delete_from_gateway, push_to_gateway, pushadd_to_gateway

from posthog import metrics
from posthog.metrics import push_registry, pushed_metrics_registry

JOB = "fixed_job"

# --- pushed_metrics_registry ---

# ruleid: pushgateway-job-name-must-be-constant
with pushed_metrics_registry(f"health_check_{kind}") as registry:
    pass

# ruleid: pushgateway-job-name-must-be-constant
with pushed_metrics_registry("health_check_" + kind) as registry:
    pass

# ruleid: pushgateway-job-name-must-be-constant
with pushed_metrics_registry("health_check_{}".format(kind)) as registry:
    pass

# ruleid: pushgateway-job-name-must-be-constant
with pushed_metrics_registry("health_check_%s" % kind) as registry:
    pass

# ruleid: pushgateway-job-name-must-be-constant
with pushed_metrics_registry(job_name) as registry:
    pass

# ruleid: pushgateway-job-name-must-be-constant
with pushed_metrics_registry(job_name=f"health_check_{kind}", timeout=5) as registry:
    pass

# ruleid: pushgateway-job-name-must-be-constant
with pushed_metrics_registry(self.job_name) as registry:
    pass

# ruleid: pushgateway-job-name-must-be-constant
with metrics.pushed_metrics_registry(f"health_check_{kind}") as registry:
    pass

# ok: pushgateway-job-name-must-be-constant
with pushed_metrics_registry("health_check") as registry:
    pass

# ok: pushgateway-job-name-must-be-constant
with pushed_metrics_registry(JOB) as registry:
    pass

# ok: pushgateway-job-name-must-be-constant
with pushed_metrics_registry(job_name="health_check", timeout=5) as registry:
    pass

# ok: pushgateway-job-name-must-be-constant
with pushed_metrics_registry(job_name=SWEEP_METRICS_JOB) as registry:
    pass

# ok: pushgateway-job-name-must-be-constant
with metrics.pushed_metrics_registry(METRICS_JOB) as registry:
    pass

# ok: pushgateway-job-name-must-be-constant
with metrics.pushed_metrics_registry(constants.METRICS_JOB) as registry:
    pass

# --- push_registry ---

# ruleid: pushgateway-job-name-must-be-constant
push_registry(f"{prefix}_failure", registry, replace_group=False)

# ruleid: pushgateway-job-name-must-be-constant
push_registry(prefix + "_failure", registry, replace_group=False)

# ruleid: pushgateway-job-name-must-be-constant
push_registry("{}_failure".format(prefix), registry, replace_group=False)

# ruleid: pushgateway-job-name-must-be-constant
push_registry("%s_failure" % prefix, registry, replace_group=False)

# ruleid: pushgateway-job-name-must-be-constant
push_registry(job_name, registry, replace_group=False, timeout=5)

# ruleid: pushgateway-job-name-must-be-constant
push_registry(registry=registry, job_name=job_name, replace_group=False)

# ruleid: pushgateway-job-name-must-be-constant
metrics.push_registry(job_name, registry, replace_group=True)

# ok: pushgateway-job-name-must-be-constant
push_registry("health_check_failure", registry, replace_group=False)

# ok: pushgateway-job-name-must-be-constant
push_registry(JOB, registry, replace_group=True)

# ok: pushgateway-job-name-must-be-constant
push_registry(job_name="health_check_failure", registry=registry, replace_group=False)

# ok: pushgateway-job-name-must-be-constant
metrics.push_registry(FAILURE_JOB, registry, replace_group=True)

# --- push_to_gateway ---

# ruleid: pushgateway-job-name-must-be-constant
push_to_gateway(address, f"health_check_{kind}", registry)

# ruleid: pushgateway-job-name-must-be-constant
push_to_gateway(address, "health_check_" + kind, registry)

# ruleid: pushgateway-job-name-must-be-constant
push_to_gateway(address, "health_check_{}".format(kind), registry)

# ruleid: pushgateway-job-name-must-be-constant
push_to_gateway(address, "health_check_%s" % kind, registry)

# ruleid: pushgateway-job-name-must-be-constant
push_to_gateway(address, job, registry)

# ruleid: pushgateway-job-name-must-be-constant
push_to_gateway(address, job=job, registry=registry)

# ruleid: pushgateway-job-name-must-be-constant
push_to_gateway(address, registry=registry, job=f"health_check_{kind}", timeout=5)

# ruleid: pushgateway-job-name-must-be-constant
prometheus_client.push_to_gateway(address, job, registry=registry)

# ruleid: pushgateway-job-name-must-be-constant
prometheus_client.push_to_gateway(address, job=job, registry=registry)

# ok: pushgateway-job-name-must-be-constant
push_to_gateway(address, "health_check", registry)

# ok: pushgateway-job-name-must-be-constant
push_to_gateway(address, job="health_check", registry=registry)

# ok: pushgateway-job-name-must-be-constant
push_to_gateway(address, JOB, registry)

# ok: pushgateway-job-name-must-be-constant
push_to_gateway(address, job=JOB, registry=registry)

# ok: pushgateway-job-name-must-be-constant
push_to_gateway(settings.PROM_PUSHGATEWAY_ADDRESS, job="health_check", registry=registry)

# ok: pushgateway-job-name-must-be-constant
prometheus_client.push_to_gateway(address, JOB, registry=registry)

# ok: pushgateway-job-name-must-be-constant
prometheus_client.push_to_gateway(address, job="health_check", registry=registry)

# --- pushadd_to_gateway ---

# ruleid: pushgateway-job-name-must-be-constant
pushadd_to_gateway(address, f"health_check_{kind}", registry)

# ruleid: pushgateway-job-name-must-be-constant
pushadd_to_gateway(address, "health_check_" + kind, registry)

# ruleid: pushgateway-job-name-must-be-constant
pushadd_to_gateway(address, "health_check_{}".format(kind), registry)

# ruleid: pushgateway-job-name-must-be-constant
pushadd_to_gateway(address, "health_check_%s" % kind, registry)

# ruleid: pushgateway-job-name-must-be-constant
pushadd_to_gateway(address, job, registry)

# ruleid: pushgateway-job-name-must-be-constant
pushadd_to_gateway(address, job=job, registry=registry)

# ruleid: pushgateway-job-name-must-be-constant
prometheus_client.pushadd_to_gateway(address, job=job, registry=registry)

# ok: pushgateway-job-name-must-be-constant
pushadd_to_gateway(address, "health_check", registry)

# ok: pushgateway-job-name-must-be-constant
pushadd_to_gateway(address, job="health_check", registry=registry)

# ok: pushgateway-job-name-must-be-constant
pushadd_to_gateway(address, JOB, registry)

# ok: pushgateway-job-name-must-be-constant
prometheus_client.pushadd_to_gateway(address, job=JOB, registry=registry)

# --- delete_from_gateway ---

# ruleid: pushgateway-job-name-must-be-constant
delete_from_gateway(address, f"health_check_{kind}")

# ruleid: pushgateway-job-name-must-be-constant
delete_from_gateway(address, "health_check_" + kind)

# ruleid: pushgateway-job-name-must-be-constant
delete_from_gateway(address, "health_check_{}".format(kind))

# ruleid: pushgateway-job-name-must-be-constant
delete_from_gateway(address, "health_check_%s" % kind)

# ruleid: pushgateway-job-name-must-be-constant
delete_from_gateway(address, job)

# ruleid: pushgateway-job-name-must-be-constant
delete_from_gateway(address, job=job)

# ruleid: pushgateway-job-name-must-be-constant
prometheus_client.delete_from_gateway(address, job=job)

# ok: pushgateway-job-name-must-be-constant
delete_from_gateway(address, "health_check")

# ok: pushgateway-job-name-must-be-constant
delete_from_gateway(address, job="health_check")

# ok: pushgateway-job-name-must-be-constant
delete_from_gateway(address, JOB)

# ok: pushgateway-job-name-must-be-constant
prometheus_client.delete_from_gateway(address, job=JOB)

# --- other calls and the nosemgrep escape hatch ---

# ok: pushgateway-job-name-must-be-constant
other_push(address, job, registry)

# ok: pushgateway-job-name-must-be-constant
registry.push_to_somewhere(job)

# ok: pushgateway-job-name-must-be-constant
# nosemgrep: pushgateway-job-name-must-be-constant -- the kinds are fixed and reviewed
with pushed_metrics_registry(f"health_check_{kind}") as registry:
    pass
