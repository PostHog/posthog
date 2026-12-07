# PostHog build for Anthropic's OSS Scanner.
#
# The scanner uses the repository root as the build context and audits /src with no network. This file
# installs the Python environment, the Node workspace and the Rust crates while the network is available.
# It also builds the Node services and the Rust services that posthog-app starts.
#
# PostgreSQL, Redis, ClickHouse and Redpanda are installed, but nothing starts them. `posthog-test-services
# start` starts the first three for the test suites. `posthog-app start` also runs PostHog itself, with the
# settings of the hobby deploy. threat_model.md says how to use both.

# Versions match the repository: .nvmrc (Node), the root Dockerfile (uv),
# docker-compose.base.yml (ClickHouse and Redpanda) and .github/workflows/ci-rust.yml (Rust).
FROM ghcr.io/astral-sh/uv:0.13.10 AS uv
FROM node:26.13.1-bookworm-slim AS node
FROM ghcr.io/posthog/clickhouse-posthog:26.9.5.2-posthog-c73aad4ad67d AS clickhouse
FROM docker.io/redpandadata/redpanda:v25.1.9 AS redpanda
FROM quay.io/coreos/etcd:v3.6.8 AS etcd

# Ubuntu 24.04 is the release that the repository's CI runs the Python and the Node suites on. The Node
# services load a native module that needs its C library version.
FROM ubuntu:24.04

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    PYTHONUTF8=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_INSTALL_DIR=/opt/uv-python \
    RUSTUP_HOME=/opt/rustup \
    CARGO_HOME=/opt/cargo \
    PATH=/src/.venv/bin:/opt/cargo/bin:$PATH

# The build packages from the root Dockerfile and rust/Dockerfile, plus the services that PostHog uses.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        brotli build-essential ca-certificates clang cmake curl git gnupg libclang-dev libffi-dev libpq-dev \
        libsasl2-dev libssl-dev libxml2-dev libxmlsec1 libxmlsec1-dev libxmlsec1-openssl libjemalloc2 \
        libatomic1 libgomp1 media-types pkg-config procps protobuf-compiler python3 tzdata zlib1g-dev \
        postgresql postgresql-contrib redis-server \
    && rm -rf /var/lib/apt/lists/*

COPY --from=uv /uv /uvx /usr/local/bin/
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
COPY --from=clickhouse /usr/bin/clickhouse /usr/bin/clickhouse
COPY --from=redpanda /opt/redpanda /opt/redpanda
COPY --from=etcd /usr/local/bin/etcd /usr/local/bin/etcdctl /usr/local/bin/
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && node --version && npm --version && clickhouse local --version && /opt/redpanda/bin/rpk version

RUN curl --proto '=https' --tlsv1.2 -fsSL https://sh.rustup.rs \
        | sh -s -- -y --no-modify-path --profile minimal --default-toolchain 1.91.1 --component rustfmt,clippy \
    && cargo --version

# posthog/conftest.py runs the persons migrations with sqlx-cli. The version is the one in .flox/env/manifest.toml.
RUN cargo install sqlx-cli --version 0.8.3 --locked --no-default-features --features native-tls,postgres \
    && rm -rf /opt/cargo/registry

# Scanner contract: the checkout lives inside the image, at /src.
COPY . /src
WORKDIR /src

# The Python environment with the development group (pytest and the test plugins), from the committed lock
# file, in /src/.venv. uv downloads the Python version that pyproject.toml pins. lxml and xmlsec build from source against the system libxml2, as in the root Dockerfile.
RUN uv sync --frozen --no-binary-package lxml --no-binary-package xmlsec \
    && rm -rf /root/.cache/uv

# tiktoken fetches its encoding files on first use, which fails with no network. The root Dockerfile caches
# the same two encodings.
ENV TIKTOKEN_CACHE_DIR=/opt/tiktoken-cache
RUN mkdir -p "$TIKTOKEN_CACHE_DIR" \
    && python -c "import tiktoken; [tiktoken.get_encoding(e) for e in ('o200k_base', 'cl100k_base')]"

# pnpm at the version that package.json pins, then every package of the Node workspace.
RUN npm install -g corepack@0.36.0 && corepack enable && corepack install && pnpm --version
RUN CI=1 HUSKY=0 pnpm install --frozen-lockfile

# The Node services (nodejs/dist) and the native modules that they load, built as in Dockerfile.node.
RUN for package in hogvm-node replay-anonymizer ai-research-v4-native nodejs; do \
        NODE_OPTIONS=--max-old-space-size=8192 bin/turbo --filter="@posthog/$package" build || exit 1; \
    done

# Every crate in rust/Cargo.lock, so that `cargo build --offline` and `cargo test --offline` work. Then debug
# builds of the Rust services that posthog-app starts.
RUN cd rust && cargo fetch --locked \
    && cargo build --locked --bin capture --bin feature-flags --bin personhog-replica --bin personhog-router \
        --bin personhog-identity --bin personhog-publisher --bin personhog-leader --bin personhog-writer \
        --bin personhog-changelog-relay --bin ingestion-consumer

# The GeoLite2 database that Django, the Node services and the flags service load for IP geolocation, fetched as in the root Dockerfile.
RUN mkdir -p share \
    && curl -fsSL --http1.1 https://mmdbcdn.posthog.net/ | brotli --decompress --output=share/GeoLite2-City.mmdb \
    && chmod 644 share/GeoLite2-City.mmdb

# Django renders these templates in many API tests. The real files come from a frontend build, which this
# image does not run.
RUN mkdir -p frontend/dist \
    && for page in index layout; do [ -e "frontend/dist/$page.html" ] || touch "frontend/dist/$page.html"; done

# PostgreSQL as in docker-compose.dev.yml: a "posthog" superuser and the "posthog" database.
RUN PG_VERSION=$(ls /etc/postgresql | sort -V | tail -n 1) \
    && printf '%s\n' \
        "listen_addresses = 'localhost'" \
        'max_connections = 1000' \
        'max_prepared_transactions = 10' \
        'fsync = off' \
        'synchronous_commit = off' \
        'full_page_writes = off' \
        > "/etc/postgresql/$PG_VERSION/main/conf.d/posthog.conf" \
    && pg_ctlcluster "$PG_VERSION" main start \
    && su postgres -c "psql -c \"CREATE USER posthog WITH SUPERUSER PASSWORD 'posthog'\"" \
    && su postgres -c "createdb -O posthog posthog" \
    && pg_ctlcluster "$PG_VERSION" main stop

# ClickHouse Keeper takes the place of ZooKeeper on port 2181. posthog-test-services writes the ClickHouse
# server configuration from docker/clickhouse/ in the checkout each time it starts the server.
RUN mkdir -p /etc/clickhouse-server /etc/clickhouse-keeper /var/lib/clickhouse /var/lib/clickhouse-keeper \
        /var/log/clickhouse-server /var/log/clickhouse-keeper \
    && ln -s /src/posthog/idl /idl \
    && printf '%s\n' \
        '<clickhouse>' \
        '    <logger><level>warning</level><log>/var/log/clickhouse-keeper/keeper.log</log></logger>' \
        '    <listen_host>127.0.0.1</listen_host>' \
        '    <keeper_server>' \
        '        <tcp_port>2181</tcp_port>' \
        '        <server_id>1</server_id>' \
        '        <log_storage_path>/var/lib/clickhouse-keeper/log</log_storage_path>' \
        '        <snapshot_storage_path>/var/lib/clickhouse-keeper/snapshots</snapshot_storage_path>' \
        '        <raft_configuration>' \
        '            <server><id>1</id><hostname>127.0.0.1</hostname><port>9234</port></server>' \
        '        </raft_configuration>' \
        '    </keeper_server>' \
        '</clickhouse>' \
        > /etc/clickhouse-keeper/keeper_config.xml

# posthog-test-services and posthog-app run from /usr/local/bin, so an edit under /src cannot break them.
RUN install -m 0755 .oss-scanner/bin/posthog-test-services .oss-scanner/bin/posthog-app /usr/local/bin/

# posthog-app reads the two keys from this file. They are random values made for this image.
RUN printf 'SECRET_KEY=%s\nENCRYPTION_SALT_KEYS=%s\n' \
        "$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')" "$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')" \
        > /etc/posthog-app.env

# The network is gone after this point. The package managers must use what the steps above fetched.
# The service settings replace the docker compose host names that the repository uses by default.
ENV UV_PYTHON_DOWNLOADS=never \
    PGHOST=localhost \
    CLICKHOUSE_HOST=localhost \
    REDIS_URL=redis://localhost:6379/ \
    KAFKA_HOSTS=localhost:9092 \
    UV_OFFLINE=1 \
    UV_FROZEN=1 \
    UV_NO_SYNC=1 \
    VIRTUAL_ENV=/src/.venv \
    COREPACK_ENABLE_NETWORK=0 \
    CARGO_NET_OFFLINE=true
