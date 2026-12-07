"""The vendor host rule and the egress domains stay in step.

Every egress domain keeps its vendor host in a private constant, and the `vendor-api-hosts-go-through-egress`
semgrep rule names that host, so a raw call to it anywhere else fails CI. This guard reads both the rule file and
the domain modules. It lives here because a change to `.semgrep/` alone runs the repo invariants but not the
egress tests.
"""

import re
import ast
from pathlib import Path

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
_EGRESS_ROOT = _REPO_ROOT / "posthog/egress"
_HOST_RULE = _REPO_ROOT / ".semgrep/rules/devex/vendor-api-hosts-go-through-egress.yaml"

# Packages under posthog/egress/ that every domain shares, rather than domains.
_SHARED_PACKAGES = {"limiter", "observability", "transport", "test"}

# GitLab and Browserless call a host that the customer or the operator configures.
_DOMAINS_OUTSIDE_THE_HOST_RULE = {"gitlab", "browserless"}

# The Content Security Policy and public asset links name the raw GitHub host, so the rule leaves it out.
_HOST_CONSTANTS_OUTSIDE_THE_HOST_RULE = {("github", "_RAW_URL")}


def _domain_dirs() -> list[Path]:
    return sorted(
        path
        for path in _EGRESS_ROOT.iterdir()
        if (path / "__init__.py").is_file() and path.name not in _SHARED_PACKAGES
    )


def _module_string_constants(tree: ast.Module) -> dict[str, str]:
    constants = {}
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            targets = statement.targets
        elif isinstance(statement, ast.AnnAssign):
            targets = [statement.target]
        else:
            continue
        if isinstance(statement.value, ast.Constant) and isinstance(statement.value.value, str):
            for target in targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = statement.value.value
    return constants


def _host_rule_regex() -> re.Pattern[str]:
    rule = yaml.safe_load(_HOST_RULE.read_text())["rules"][0]
    regex = next(item["metavariable-regex"]["regex"] for item in rule["patterns"] if "metavariable-regex" in item)
    return re.compile(regex)


def _host_constants(domain: Path) -> dict[str, str]:
    hosts = {}
    for module_name in ("transport.py", "client.py"):
        module = domain / module_name
        if not module.is_file():
            continue
        constants = _module_string_constants(ast.parse(module.read_text()))
        hosts.update({name: value for name, value in constants.items() if value.startswith("https://")})
    return hosts


def test_every_domain_host_is_private_and_in_the_vendor_host_rule() -> None:
    regex = _host_rule_regex()
    domains = [domain for domain in _domain_dirs() if domain.name not in _DOMAINS_OUTSIDE_THE_HOST_RULE]
    uncovered = [
        f"{domain.name}: {host}"
        for domain in domains
        for name, host in _host_constants(domain).items()
        if (domain.name, name) not in _HOST_CONSTANTS_OUTSIDE_THE_HOST_RULE and not regex.match(host)
    ]
    # A caller that imports a public host constant can send a raw call that the rule cannot see.
    exported = [
        f"{domain.name}.{name}" for domain in domains for name in _host_constants(domain) if not name.startswith("_")
    ]
    # A domain that builds its host some other way would skip both checks above without a sound.
    hostless = [domain.name for domain in domains if not _host_constants(domain)]
    assert uncovered == []
    assert exported == []
    assert hostless == []
