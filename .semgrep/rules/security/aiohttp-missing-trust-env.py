# Test cases for aiohttp-missing-trust-env rule
# ruff: noqa: F841, E501 — assignments exist solely to give semgrep something to match

import aiohttp
import requests
from aiohttp import ClientSession

from posthog.egress.transport.async_client import EnvironmentProxyRequest
from posthog.egress.transport.async_client import EnvironmentProxyRequest as ProxyRequest

# ============================================================
# Should flag: ClientSession without trust_env
# ============================================================


async def test_no_trust_env():
    # ruleid: aiohttp-missing-trust-env
    async with aiohttp.ClientSession() as session:
        pass


async def test_no_trust_env_with_other_kwargs():
    timeout = aiohttp.ClientTimeout(total=30)
    # ruleid: aiohttp-missing-trust-env
    async with aiohttp.ClientSession(timeout=timeout, proxy="http://proxy.example.com") as session:
        pass


async def test_no_trust_env_assigned():
    # ruleid: aiohttp-missing-trust-env
    session = aiohttp.ClientSession()


async def test_no_trust_env_bare_import():
    # ruleid: aiohttp-missing-trust-env
    async with ClientSession() as session:
        pass


async def test_fixed_environment_proxy(url):
    # ruleid: aiohttp-missing-trust-env
    session = ClientSession(
        trust_env=False,
        proxy=requests.utils.select_proxy(url, requests.utils.get_environ_proxies(url)),
    )


# ============================================================
# Should flag: trust_env explicitly set to False (external call
# should go through proxy — use nosemgrep to opt out)
# ============================================================


async def test_arbitrary_request_class():
    # ruleid: aiohttp-missing-trust-env
    async with aiohttp.ClientSession(trust_env=False, request_class=aiohttp.ClientRequest) as session:
        pass


async def test_trust_env_false_bare():
    # ruleid: aiohttp-missing-trust-env
    session = ClientSession(trust_env=False, proxy=None, timeout=aiohttp.ClientTimeout(total=5))


async def test_trust_env_true():
    # ok: aiohttp-missing-trust-env
    async with aiohttp.ClientSession(trust_env=True) as session:
        pass


async def test_trust_env_true_with_kwargs():
    timeout = aiohttp.ClientTimeout(total=30)
    # ok: aiohttp-missing-trust-env
    async with aiohttp.ClientSession(trust_env=True, timeout=timeout) as session:
        pass


async def test_environment_proxy_request():
    # ok: aiohttp-missing-trust-env
    session = aiohttp.ClientSession(
        trust_env=False,
        request_class=EnvironmentProxyRequest,
    )


async def test_trust_env_true_bare_import():
    # ok: aiohttp-missing-trust-env
    async with ClientSession(trust_env=True) as session:
        pass


async def test_environment_proxy_request_alias():
    # ok: aiohttp-missing-trust-env
    session = ClientSession(
        request_class=ProxyRequest,
        trust_env=False,
    )
