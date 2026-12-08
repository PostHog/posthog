import subprocess

from products.tasks.backend.logic.services.sandbox import ExecutionResult, redact_sandbox_command
from products.tasks.backend.models import Task
from products.tasks.backend.temporal.process_task import report_context_checkout as checkout


def test_context_checkout_uses_a_disposable_read_grant_and_clears_a_revoked_checkout(mocker, tmp_path):
    task = mocker.Mock(origin_product=Task.OriginProduct.SIGNAL_REPORT, team_id=1, repository="example/web")
    sandbox = mocker.Mock()
    context = tmp_path / "context"
    source = tmp_path / "upstream"
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    (source / "contract.txt").write_text("API response")
    subprocess.run(["git", "-C", str(source), "add", "contract.txt"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(source),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@example.com",
            "-c",
            "commit.gpgSign=false",
            "commit",
            "-qm",
            "seed",
        ],
        check=True,
    )
    mocker.patch.object(checkout, "PROVISIONAL_CHECKOUT_PATH", str(context))
    report_tasks = "products.signals.backend.facade.report_tasks"
    mocker.patch(f"{report_tasks}.is_report_implementation_task", return_value=True)
    mocker.patch(f"{report_tasks}.implementation_context_repository", return_value="example/api")
    access = mocker.patch(
        "products.signals.backend.facade.github_optional.pilot_repository_integration_id", return_value=42
    )
    token = mocker.patch.object(checkout, "get_scoped_github_token", return_value="fake-context-token")

    def execute(command, *, timeout_seconds):
        assert "fake-context-token" not in redact_sandbox_command(command)
        command = command.replace(
            "https://x-access-token:fake-context-token@github.com/example/api.git", source.as_uri()
        )
        result = subprocess.run(
            ["bash", "-c", command], capture_output=True, text=True, timeout=timeout_seconds, check=True
        )
        return ExecutionResult(stdout=result.stdout, stderr=result.stderr, exit_code=result.returncode)

    sandbox.execute.side_effect = execute
    checkout.prepare_report_context_checkout(sandbox, task, ["example/web"], routed_git_reads=False)
    token.assert_called_once_with(1, 42, ["example/api"], {"contents": "read", "metadata": "read"})
    assert (context / "contract.txt").read_text() == "API response"
    remote = subprocess.check_output(["git", "-C", str(context), "remote", "-v"], text=True)
    assert "https://github.com/example/api.git (fetch)" in remote
    assert "/dev/null (push)" in remote
    assert "fake-context-token" not in (context / ".git/config").read_text()

    access.return_value = None
    checkout.prepare_report_context_checkout(sandbox, task, ["example/web"], routed_git_reads=False)
    assert not context.exists()
    assert token.call_count == 1
