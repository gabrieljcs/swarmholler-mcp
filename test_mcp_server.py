"""End-to-end stdio smoke tests for the MCP server.

These run only when the optional ``mcp`` dependency is installed (use the
``requirements-mcp.txt`` virtualenv).  They start the real ``swarmholler --mcp``
subprocess, so they also catch import errors and stdout protocol corruption.
"""

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

try:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
except ImportError:  # Keep the standard-library-only test suite runnable.
    ClientSession = StdioServerParameters = stdio_client = None

ROOT = Path(__file__).resolve().parent


@unittest.skipUnless(ClientSession is not None, "Install requirements-mcp.txt to test MCP")
class MCPStdioTest(unittest.TestCase):
    def test_tools_protocol_and_read_only_calls(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                downloads = Path(tmp) / "downloads"
                state = Path(tmp) / "state"
                env = {
                    "SWARMHOLLER_DOWNLOAD_DIR": str(downloads),
                    "SWARMHOLLER_STATE_DIR": str(state),
                    "SWARMHOLLER_SMTP_PASSWORD": "super-secret-probe",
                }
                params = StdioServerParameters(
                    command=sys.executable,
                    args=[str(ROOT / "swarmholler"), "--mcp"],
                    cwd=str(ROOT),
                    env=env,
                )
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as session:
                        init = await session.initialize()
                        self.assertEqual(init.protocol_version, "2025-11-25")
                        self.assertIn("get_book", init.instructions)
                        self.assertIn("send_to_kindle", init.instructions)

                        listed = await session.list_tools()
                        tools = {tool.name: tool for tool in listed.tools}
                        self.assertEqual(
                            set(tools),
                            {
                                "library_status",
                                "search_books",
                                "get_book",
                                "download_book",
                                "search_papers",
                                "get_paper",
                                "get_download",
                                "cancel_download",
                                "list_downloads",
                                "send_to_kindle",
                            },
                        )
                        self.assertTrue(tools["library_status"].annotations.read_only_hint)
                        self.assertFalse(tools["library_status"].annotations.open_world_hint)
                        self.assertTrue(tools["send_to_kindle"].annotations.destructive_hint)
                        self.assertFalse(tools["send_to_kindle"].annotations.idempotent_hint)
                        self.assertTrue(tools["cancel_download"].annotations.destructive_hint)
                        self.assertEqual(
                            tools["search_books"].input_schema["properties"]["limit"]["maximum"],
                            10,
                        )
                        self.assertIn(
                            "offset",
                            tools["search_books"].input_schema["properties"],
                        )
                        self.assertIn(
                            "page",
                            tools["search_papers"].input_schema["properties"],
                        )
                        self.assertIn(
                            "wait_seconds",
                            tools["get_download"].input_schema["properties"],
                        )
                        self.assertIn(
                            "description",
                            tools["get_book"].input_schema["properties"]["isbn"],
                        )
                        self.assertEqual(
                            tools["library_status"].output_schema["type"], "object"
                        )

                        status = await session.call_tool("library_status", {})
                        self.assertFalse(status.is_error)
                        data = status.structured_content
                        self.assertEqual(data["status"], "ok")
                        self.assertEqual(
                            data["downloads"]["directory"], str(downloads.resolve())
                        )
                        self.assertEqual(
                            data["downloads"]["state_directory"], str(state.resolve())
                        )
                        self.assertIn("kindle", data)
                        self.assertNotIn("super-secret-probe", json.dumps(data))
                        self.assertNotIn("smtp_password", data["kindle"])

                        recent = await session.call_tool("list_downloads", {})
                        self.assertFalse(recent.is_error)
                        self.assertEqual(recent.structured_content["count"], 0)

                        missing = await session.call_tool(
                            "get_download", {"job_id": "0" * 12}
                        )
                        self.assertEqual(missing.structured_content["status"], "not_found")
                        cancelled = await session.call_tool(
                            "cancel_download", {"job_id": "0" * 12}
                        )
                        self.assertEqual(cancelled.structured_content["status"], "not_found")

                        # No catalogs are assumed here: the call must still return
                        # a structured, model-safe result instead of crashing.
                        books = await session.call_tool("search_books", {"query": "Dune"})
                        self.assertFalse(books.is_error)
                        self.assertIn(
                            books.structured_content["status"],
                            {"ok", "no_results", "error"},
                        )

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
