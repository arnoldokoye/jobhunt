import asyncio
import re
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from jobhunt.service import JobHunt


def test_stdio_server_tool_contract(tmp_path):
    JobHunt(tmp_path).init()
    parameters = StdioServerParameters(
        command=sys.executable, args=["-m", "jobhunt", "--home", str(tmp_path), "mcp"],
    )

    async def check_server():
        async with stdio_client(parameters) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                assert {tool.name for tool in tools} == {
                    "find_jobs", "rank_jobs", "get_queue", "get_job", "plan_answers",
                    "log_applied", "log_outcome", "get_stats", "get_profile_facts",
                }
                prohibited = re.compile(
                    r"submi[ts]|submit|send|sign[\s_-]*in|log[\s_-]*in|create[\s_-]+account",
                    re.I,
                )
                for tool in tools:
                    assert tool.description
                    assert "never submits" in tool.description.lower()
                    description = tool.description.lower().replace("never submits", "")
                    assert prohibited.search(tool.name + " " + description) is None
                response = await session.call_tool("plan_answers", {
                    "fields": [
                        {"label": "Email", "type": "email", "options": []},
                        {"label": "I certify the information is accurate", "type": "checkbox"},
                    ],
                })
                assert not response.isError
                answers = response.structuredContent["result"]
                assert answers[0]["answer"] == "jordan.rivera@example.com"
                assert answers[1]["status"] == "ASK_USER"
                response = await session.call_tool("log_applied", {
                    "job_id": "job-1",
                    "confirmed": False,
                })
                assert response.isError

    asyncio.run(asyncio.wait_for(check_server(), timeout=15))
