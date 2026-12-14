"""Tool-calling loop on the OpenAI responses API, for models that reason between tool calls."""

import json
import uuid
import asyncio
import argparse
from contextlib import AsyncExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import certifi
from openai import AsyncOpenAI, DefaultAsyncHttpxClient

if TYPE_CHECKING:
    # The harness bundles the MCP helpers into the generated script ahead of this module.
    from verifiers.v1.harnesses.utils.mcp import call_mcp, connect_mcp  # noqa: TC004


def read_staged(path: str) -> bytes:
    if not path:
        return b""
    file = Path(path)
    data = file.read_bytes()
    file.unlink()
    return data


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--api-key", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--reasoning-effort", required=True)
    parser.add_argument("--system-prompt-file", default="")
    parser.add_argument("--initial-messages-file", default="")
    parser.add_argument("--mcp-config", default="")
    parser.add_argument("--tool-interception-url", default="")
    return parser.parse_args()


async def denied_output(
    client: httpx.AsyncClient, args: argparse.Namespace, call: dict, arguments: object
) -> str | None:
    response = await client.post(
        args.tool_interception_url,
        headers={"Authorization": f"Bearer {args.api_key}"},
        json={"tool_call_id": call["call_id"], "name": call["name"], "arguments": arguments},
    )
    response.raise_for_status()
    decision = response.json()
    if decision["action"] == "stop":
        raise RuntimeError(decision["reason"])
    if decision["action"] == "deny":
        return str(decision["message"].get("content", ""))
    return None


async def tool_output(
    args: argparse.Namespace, gate: httpx.AsyncClient | None, call: dict, dispatch: dict, servers: dict
) -> str:
    try:
        arguments = json.loads(call.get("arguments") or "{}")
    except json.JSONDecodeError as error:
        return f"error: invalid JSON in tool arguments ({error}); resend the call with valid JSON"
    if gate is not None:
        denied = await denied_output(gate, args, call, arguments)
        if denied is not None:
            return denied
    if not isinstance(arguments, dict):
        return f"error: tool arguments must be a JSON object, got {type(arguments).__name__}; resend as an object"
    if call["name"] not in dispatch:
        return f"error: unknown tool {call['name']!r}"
    content = await call_mcp(servers, dispatch, call["name"], arguments)
    if isinstance(content, str):
        return content
    return "\n".join(part.get("text", "") for part in content)


async def main() -> None:
    args = parse_args()
    system_prompt = read_staged(args.system_prompt_file).decode()
    items: list[dict] = json.loads(read_staged(args.initial_messages_file) or b"[]")
    client = AsyncOpenAI(
        base_url=args.base_url,
        api_key=args.api_key,
        timeout=httpx.Timeout(None, connect=5.0),
        http_client=DefaultAsyncHttpxClient(verify=certifi.where()),
        # The gateway hashes this header to choose a provider. Without it each request can reach a different
        # provider, and a provider rejects encrypted reasoning that another provider issued.
        default_headers={"X-PostHog-Session-Id": str(uuid.uuid4())},
    )
    gate = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=5.0)) if args.tool_interception_url else None
    config = json.loads(args.mcp_config or "{}")
    async with AsyncExitStack() as stack:
        chat_tools, dispatch, servers = await asyncio.wait_for(connect_mcp(config, stack), timeout=60)
        tools = [{"type": "function", **tool["function"]} for tool in chat_tools]
        while True:
            request: dict[str, Any] = {
                "model": args.model,
                "instructions": system_prompt or None,
                "input": items,
                "tools": tools,
                "reasoning": {"effort": args.reasoning_effort},
                # Nothing is stored upstream, so reasoning travels back in each request.
                "store": False,
                "include": ["reasoning.encrypted_content"],
            }
            response = await client.responses.create(**request)
            output = [item.model_dump(exclude_none=True) for item in response.output]
            items.extend(output)
            calls = [item for item in output if item["type"] == "function_call"]
            if not calls:
                break
            for call in calls:
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": call["call_id"],
                        "output": await tool_output(args, gate, call, dispatch, servers),
                    }
                )
    if gate is not None:
        await gate.aclose()


if __name__ == "__main__":
    asyncio.run(main())
