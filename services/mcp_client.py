"""
PeculiarAI Model Context Protocol (MCP) Client
Supports discovery and execution of remote MCP tools via standard JSON-RPC 2.0.
"""
import os
import json
import logging
from typing import Dict, Any, List, Optional
import httpx

from security.input_guard import safe_fetch_url, validate_safe_public_url

logger = logging.getLogger("peculiar_mcp")

class MCPClient:
    """Async MCP client interacting with remote Model Context Protocol servers."""

    def __init__(self, server_url: str, auth_token: Optional[str] = None, timeout: float = 15.0):
        self.server_url = validate_safe_public_url(server_url).rstrip("/")
        self.auth_token = auth_token
        self.timeout = timeout

    def _headers(self) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json"
        }
        if self.auth_token:
            headers["Authorization"] = f"Bearer {self.auth_token}"
        return headers

    async def list_tools(self) -> List[Dict[str, Any]]:
        """Queries the MCP server for available tools via tools/list."""
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/list",
            "params": {}
        }
        try:
            resp = await safe_fetch_url(
                self.server_url,
                method="POST",
                timeout=self.timeout,
                headers=self._headers(),
                json_body=payload,
            )
            if resp.status_code == 200:
                data = resp.json()
                result = data.get("result", {})
                tools = result.get("tools", [])
                return tools
            logger.warning("MCP list_tools returned status %s", resp.status_code)
        except Exception as exc:
            logger.error("MCP list_tools error: %s", type(exc).__name__)

        return []

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Invokes an MCP tool via tools/call."""
        payload = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": name,
                "arguments": arguments
            }
        }
        try:
            resp = await safe_fetch_url(
                self.server_url,
                method="POST",
                timeout=self.timeout,
                headers=self._headers(),
                json_body=payload,
            )
            if resp.status_code == 200:
                data = resp.json()
                if "error" in data:
                    return {"ok": False, "error": "Remote MCP tool execution failed."}
                return {"ok": True, "data": data.get("result", {})}
            return {
                "ok": False,
                "error": f"MCP server returned HTTP {resp.status_code}."
            }
        except Exception as exc:
            logger.error("MCP call_tool error for %s: %s", name, type(exc).__name__)
            return {"ok": False, "error": "MCP server request failed."}


async def discover_and_cache_mcp_tools(chat_id: int, server_name: str, server_url: str, auth_token: Optional[str] = None) -> List[Dict[str, Any]]:
    """Discovers tools from an MCP server and updates user_mcp_servers cache."""
    import db
    client = MCPClient(server_url, auth_token=auth_token)
    tools = await client.list_tools()
    db.save_user_mcp_server(
        chat_id=chat_id,
        server_name=server_name,
        server_url=server_url,
        auth_token=auth_token,
        tools_cache=tools
    )
    return tools

