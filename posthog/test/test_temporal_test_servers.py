from pathlib import Path

import pytest
from unittest.mock import AsyncMock, Mock

from posthog.test import temporal_test_servers


@pytest.mark.parametrize("missing_method", ["start_local", "start_time_skipping"])
def test_verified_servers_require_both_executables(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, missing_method: str
) -> None:
    monkeypatch.setenv("POSTHOG_TEMPORAL_TEST_SERVER_DIR", str(tmp_path))
    monkeypatch.setenv("TEMPORAL_VERSION_CHECK_DISABLED", "1")
    download = Mock()
    monkeypatch.setattr(temporal_test_servers, "_prepare", download)
    for method in temporal_test_servers.SERVERS:
        if method != missing_method:
            executable = temporal_test_servers._binary_path(method, tmp_path)
            executable.touch(mode=0o700)

    with pytest.raises(temporal_test_servers.TemporalServerDownloadError, match=missing_method):
        temporal_test_servers.install()

    download.assert_not_called()


@pytest.mark.asyncio
async def test_verified_servers_use_only_the_provisioned_executables(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("POSTHOG_TEMPORAL_TEST_SERVER_DIR", str(tmp_path))
    monkeypatch.setenv("TEMPORAL_VERSION_CHECK_DISABLED", "1")
    download = Mock()
    monkeypatch.setattr(temporal_test_servers, "_prepare", download)
    start_local = AsyncMock()
    start_time_skipping = AsyncMock()

    class TestEnvironment:
        pass

    monkeypatch.setattr(TestEnvironment, "start_local", start_local, raising=False)
    monkeypatch.setattr(TestEnvironment, "start_time_skipping", start_time_skipping, raising=False)
    monkeypatch.setattr(temporal_test_servers, "WorkflowEnvironment", TestEnvironment)

    dev_server = temporal_test_servers._binary_path("start_local", tmp_path)
    test_server = temporal_test_servers._binary_path("start_time_skipping", tmp_path)
    dev_server.touch(mode=0o700)
    test_server.touch(mode=0o700)

    temporal_test_servers.install()
    await temporal_test_servers.WorkflowEnvironment.start_local(dev_server_download_version="latest")
    await temporal_test_servers.WorkflowEnvironment.start_time_skipping()

    download.assert_not_called()
    start_local.assert_awaited_once_with(dev_server_existing_path=str(dev_server), dev_server_download_version="latest")
    start_time_skipping.assert_awaited_once_with(test_server_existing_path=str(test_server))
