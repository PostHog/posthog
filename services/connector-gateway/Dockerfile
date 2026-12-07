#
# Connector gateway worker image: the main PostHog image plus the worker's entry point. The worker runs the
# warehouse source classes of the main image, so it must carry the application code of the same commit. Build
# it FROM the main image digest of that commit, as Dockerfile.dagster-ml does.
#
# Build with (the build context is this directory):
#   docker build -f services/connector-gateway/Dockerfile \
#       --build-arg BASE_IMAGE=<registry>/posthog-cloud@<digest> services/connector-gateway
#
# No default: a floating base tag would let the image drift from the main image of its commit.
ARG BASE_IMAGE

FROM ${BASE_IMAGE}
SHELL ["/bin/bash", "-e", "-o", "pipefail", "-c"]

COPY --chown=posthog:posthog worker /code/services/connector-gateway/worker

# The directory name has a hyphen, so it is not a package: the worker is the top-level package `worker`.
# The settings module applies the environment defaults that keep stores unreachable, so do not set DATABASE_URL,
# REDIS_URL, CLICKHOUSE_HOST, KAFKA_HOSTS or TEMPORAL_HOST for this deployment.
ENV PYTHONPATH=/python-runtime:/code:/code/services/connector-gateway \
    DJANGO_SETTINGS_MODULE=posthog.settings.connector_gateway \
    OPT_OUT_CAPTURE=1

# The listener serves TLS only. The deployment mounts the cert-manager certificate and sets
# CONNECTOR_GATEWAY_TLS_CERT_FILE and CONNECTOR_GATEWAY_TLS_KEY_FILE (and CONNECTOR_GATEWAY_TLS_CLIENT_CA_FILE for mutual TLS).
WORKDIR /code
USER posthog
EXPOSE 8815 8001

# tini handles SIGTERM as PID 1 and forwards it, so the worker drains before it stops.
ENTRYPOINT ["tini", "--"]
CMD ["python", "-m", "worker.server"]
