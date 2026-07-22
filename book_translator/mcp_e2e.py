from __future__ import annotations

import argparse
import asyncio
import json
import os

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def run(job_id: str, tenant_id: str) -> dict[str, object]:
    child_env = dict(os.environ)
    child_env["MCP_TENANT_ID"] = tenant_id
    parameters = StdioServerParameters(
        command="python",
        args=["-m", "book_translator.mcp_server"],
        env=child_env,
    )
    async with stdio_client(parameters) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = {tool.name for tool in tools.tools}
            expected = {
                "submit_translation", "translation_status", "retry_translation",
                "cancel_translation", "search_document",
            }
            if names != expected:
                raise RuntimeError(f"Unexpected MCP tool inventory: {sorted(names)}")
            status_result = await session.call_tool("translation_status", {"job_id": job_id})
            search_result = await session.call_tool("search_document", {
                "job_id": job_id,
                "question": "harness evidence API URL",
                "top_k": 3,
            })
            if status_result.isError or search_result.isError:
                raise RuntimeError("MCP call returned a tool error.")
            status = json.loads(status_result.content[0].text)
            search = json.loads(search_result.content[0].text)
            if status["status"] != "succeeded" or not status["final_ready"]:
                raise RuntimeError(f"MCP returned a non-released job: {status}")
            if not search["passages"]:
                raise RuntimeError("MCP search returned no passages.")
            return {
                "tools": sorted(names),
                "job_status": status["status"],
                "final_ready": status["final_ready"],
                "passages": len(search["passages"]),
                "citations": [item["citation"] for item in search["passages"]],
            }


def main() -> None:
    parser = argparse.ArgumentParser(description="Exercise the MCP stdio boundary as a client.")
    parser.add_argument("job_id")
    parser.add_argument("--tenant-id", default="e2e-tenant")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(args.job_id, args.tenant_id)), indent=2))


if __name__ == "__main__":
    main()
