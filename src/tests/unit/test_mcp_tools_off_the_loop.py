import asyncio
import threading

from mcp.shared.memory import create_connected_server_and_client_session

from src.utils.native_callables import NativeFastMCP


def test_a_waiting_tool_leaves_the_server_free_for_other_requests():
    server = NativeFastMCP("test")
    answered = threading.Event()

    @server.tool()
    def wait_for_an_answer() -> bool:
        return answered.wait(timeout=5)

    @server.tool()
    async def answer() -> bool:
        answered.set()
        return True

    async def run():
        async with create_connected_server_and_client_session(
            server._mcp_server
        ) as client:
            waiting = asyncio.create_task(client.call_tool("wait_for_an_answer", {}))
            await asyncio.sleep(0.2)
            await client.call_tool("answer", {})
            return await waiting

    result = asyncio.run(run())
    assert result.structuredContent == {"result": True}
