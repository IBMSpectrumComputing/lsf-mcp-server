# Copyright 2026 IBM
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Main MCP server implementation for LSF."""

import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from .auth import AuthManager
from .lsf_client import LSFClient
from .tools import ClusterTools, FileTools, JobTools

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    stream=sys.stderr
)
logger = logging.getLogger(__name__)


def _unique_cluster_aliases(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate JSON keys before one alias can overwrite another."""
    aliases = dict(pairs)
    if len(aliases) != len(pairs):
        raise ValueError("Duplicate cluster alias")
    return aliases


def _cluster_urls(legacy_url: str | None) -> dict[str, str]:
    """Read configured aliases, using the file as the full cluster list when set."""
    filename = os.getenv("LSF_CLUSTERS_FILE")
    source = "LSF_CLUSTERS_FILE" if filename else "LSF_SERVER_URLS"
    if filename:
        try:
            raw = Path(filename).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"Cannot read LSF_CLUSTERS_FILE: {filename}") from exc
    else:
        raw = os.getenv("LSF_SERVER_URLS")
    if raw is None:
        return {"default": legacy_url} if legacy_url else {}

    message = f"{source} must define a non-empty JSON object with unique aliases and HTTP(S) URLs"
    try:
        urls = json.loads(raw, object_pairs_hook=_unique_cluster_aliases)
        if not isinstance(urls, dict) or not urls:
            raise ValueError(message)
        for alias, url in urls.items():
            if not alias or alias.strip() != alias or not isinstance(url, str):
                raise ValueError(message)
            parts = urlsplit(url)
            if (
                parts.scheme not in {"http", "https"}
                or not parts.hostname
                or parts.port == 0
                or parts.username is not None
                or parts.query
                or parts.fragment
                or any(char.isspace() for char in url)
            ):
                raise ValueError(message)
    except ValueError:
        raise ValueError(message) from None

    if (
        not filename
        and legacy_url
        and legacy_url.rstrip("/") not in {url.rstrip("/") for url in urls.values()}
    ):
        if "default" in urls:
            raise ValueError("Cluster alias 'default' is reserved for the existing LSF_SERVER_URL")
        urls = {"default": legacy_url, **urls}
    return urls


class _ClusterConnection:
    """Keep the HTTP client, session, and tool handlers for one LWS endpoint."""

    def __init__(self, url: str, username: str, password: str, ca_cert: str | None):
        self.client = LSFClient(url, ca_cert=ca_cert)
        self.auth = AuthManager(self.client, username, password)
        self.job_tools = JobTools(self.client, self.auth)
        self.cluster_tools = ClusterTools(self.client, self.auth)
        self.file_tools = FileTools(self.client, self.auth)

    async def close(self) -> None:
        try:
            if self.auth.is_authenticated():
                await self.auth.logout()
        finally:
            await self.client.close()


class LSFMCPServer:
    """MCP Server for LSF operations."""

    def __init__(self):
        """Initialize the LSF MCP server."""
        urls = _cluster_urls(os.getenv("LSF_SERVER_URL"))
        username = os.getenv("LSF_USERNAME")
        password = os.getenv("LSF_PASSWORD")
        ca_cert = os.getenv("LSF_CA_CERT")
        if not urls or not username or not password:
            raise ValueError(
                "Missing required environment variables: "
                "set LSF_CLUSTERS_FILE, LSF_SERVER_URLS, or LSF_SERVER_URL. "
                "Also set LSF_USERNAME and LSF_PASSWORD."
            )

        self._clusters = {
            alias: _ClusterConnection(url, username, password, ca_cert)
            for alias, url in urls.items()
        }

        # Build the tool list once
        self._tools = self._build_tool_list()
        cluster_property = {
            "type": "string",
            "enum": list(self._clusters),
            "description": "Target LSF cluster alias. Use list_clusters to discover aliases.",
        }
        for tool in self._tools:
            tool.input_schema["properties"]["cluster"] = cluster_property
            if len(self._clusters) > 1:
                tool.input_schema.setdefault("required", []).append("cluster")
        self._tools.append(
            types.Tool(
                name="list_clusters",
                description="List the configured cluster aliases without contacting LWS.",
                input_schema={"type": "object", "properties": {}},
            )
        )

        # Create server with mcp 2.x constructor-based handler registration
        self.server = Server(
            "lsf-mcp-server",
            on_list_tools=self._handle_list_tools,
            on_call_tool=self._handle_call_tool,
        )

    def _build_tool_list(self) -> list[types.Tool]:
        """Return the static list of available tools."""
        return [
            types.Tool(
                name="submit_job",
                description="Submit a job to the LSF cluster. Supports both simple mode (common parameters) and advanced mode (full LSF options).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "command": {
                            "type": "string",
                            "description": "Command to execute"
                        },
                        "job_name": {
                            "type": "string",
                            "description": "Job name (optional)"
                        },
                        "queue": {
                            "type": "string",
                            "description": "Queue name (optional)"
                        },
                        "num_processors": {
                            "type": "integer",
                            "description": "Number of processors (optional)"
                        },
                        "memory_mb": {
                            "type": "integer",
                            "description": "Memory in MB (optional)"
                        },
                        "wall_time": {
                            "type": "string",
                            "description": "Wall time limit in HH:MM format (optional)"
                        },
                        "output_file": {
                            "type": "string",
                            "description": "Standard output file path (optional)"
                        },
                        "error_file": {
                            "type": "string",
                            "description": "Standard error file path (optional)"
                        },
                        "working_directory": {
                            "type": "string",
                            "description": "Working directory (optional)"
                        },
                        "advanced_options": {
                            "type": "string",
                            "description": "Advanced LSF options string for full control (optional)"
                        }
                    },
                    "required": ["command"]
                }
            ),
            types.Tool(
                name="query_jobs",
                description="Query job status and information. Can filter by job ID, user, queue, or status.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "job_id": {
                            "type": "string",
                            "description": "Specific job ID to query (optional)"
                        },
                        "user": {
                            "type": "string",
                            "description": "Filter by username (optional)"
                        },
                        "queue": {
                            "type": "string",
                            "description": "Filter by queue name (optional)"
                        },
                        "status": {
                            "type": "string",
                            "description": "Filter by job status (optional)"
                        }
                    }
                }
            ),
            types.Tool(
                name="kill_job",
                description="Kill a running or pending job.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "job_id": {
                            "type": "string",
                            "description": "Job ID to kill"
                        },
                        "force": {
                            "type": "boolean",
                            "description": "Force kill the job (optional, default: false)"
                        }
                    },
                    "required": ["job_id"]
                }
            ),
            types.Tool(
                name="list_hosts",
                description="List LSF cluster hosts with their status and load information.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "host_name": {
                            "type": "string",
                            "description": "Specific host name to query (optional)"
                        }
                    }
                }
            ),
            types.Tool(
                name="list_queues",
                description="List available LSF queues with their configuration and status.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "queue_name": {
                            "type": "string",
                            "description": "Specific queue name to query (optional)"
                        }
                    }
                }
            ),
            types.Tool(
                name="check_load",
                description="Check system load on LSF cluster hosts.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "host_name": {
                            "type": "string",
                            "description": "Specific host to check (optional)"
                        }
                    }
                }
            ),
            types.Tool(
                name="list_host_info",
                description="Get detailed host information including resources and configuration.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "host_name": {
                            "type": "string",
                            "description": "Specific host name to query (optional)"
                        }
                    }
                }
            ),
            types.Tool(
                name="get_cluster_id",
                description="Get LSF cluster identifier and version information.",
                input_schema={
                    "type": "object",
                    "properties": {}
                }
            ),
            types.Tool(
                name="get_cluster_info",
                description="Get comprehensive LSF cluster information via API.",
                input_schema={
                    "type": "object",
                    "properties": {}
                }
            ),
            types.Tool(
                name="upload_file",
                description="Upload a file to the LSF server.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "local_path": {
                            "type": "string",
                            "description": "Path to local file to upload"
                        },
                        "remote_path": {
                            "type": "string",
                            "description": "Destination path on LSF server"
                        }
                    },
                    "required": ["local_path", "remote_path"]
                }
            ),
            types.Tool(
                name="download_file",
                description="Download a file from the LSF server.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "remote_path": {
                            "type": "string",
                            "description": "Path on LSF server"
                        },
                        "local_path": {
                            "type": "string",
                            "description": "Local destination path (optional, returns content if not provided)"
                        }
                    },
                    "required": ["remote_path"]
                }
            ),
            types.Tool(
                name="list_files",
                description="List files in a directory on the LSF server.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Directory path to list"
                        }
                    },
                    "required": ["path"]
                }
            ),
            types.Tool(
                name="delete_file",
                description="Delete a file on the LSF server.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "file_path": {
                            "type": "string",
                            "description": "Path to file to delete"
                        }
                    },
                    "required": ["file_path"]
                }
            ),
        ]

    async def _handle_list_tools(
        self,
        ctx: Any,
        params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        """Handle tools/list requests."""
        return types.ListToolsResult(tools=self._tools)

    async def _handle_call_tool(
        self,
        ctx: Any,
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        """Handle tools/call requests."""
        name = params.name
        arguments: dict[str, Any] = dict(params.arguments) if params.arguments else {}
        try:
            if name == "list_clusters":
                result = {"success": True, "clusters": list(self._clusters)}
            else:
                if "cluster" not in arguments and len(self._clusters) == 1:
                    arguments["cluster"] = next(iter(self._clusters))
                alias = arguments.pop("cluster", None)
                if not isinstance(alias, str) or alias not in self._clusters:
                    choices = ", ".join(self._clusters)
                    raise ValueError(
                        f"Specify a configured cluster alias. Available clusters: {choices}"
                    )
                cluster = self._clusters[alias]
                handlers = {
                    "submit_job": cluster.job_tools.submit_job,
                    "query_jobs": cluster.job_tools.query_jobs,
                    "kill_job": cluster.job_tools.kill_job,
                    "list_hosts": cluster.cluster_tools.list_hosts,
                    "list_queues": cluster.cluster_tools.list_queues,
                    "check_load": cluster.cluster_tools.check_load,
                    "list_host_info": cluster.cluster_tools.list_host_info,
                    "get_cluster_id": cluster.cluster_tools.get_cluster_id,
                    "get_cluster_info": cluster.cluster_tools.get_cluster_info,
                    "upload_file": cluster.file_tools.upload_file,
                    "download_file": cluster.file_tools.download_file,
                    "list_files": cluster.file_tools.list_files,
                    "delete_file": cluster.file_tools.delete_file,
                }
                if name not in handlers:
                    raise ValueError(f"Unknown tool: {name}")
                if name in {"get_cluster_id", "get_cluster_info"}:
                    arguments.clear()
                result = await handlers[name](**arguments)

            result_text = json.dumps(result, indent=2)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=result_text)]
            )

        except Exception as e:
            logger.error(f"Error executing tool {name}: {str(e)}")
            error_result = {"success": False, "error": str(e), "tool": name}
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(error_result, indent=2))],
                is_error=True,
            )

    async def run(self):
        """Run the MCP server."""
        logger.info("Starting LSF MCP Server")
        logger.info("Configured clusters: %s", ", ".join(self._clusters))

        try:
            # Don't authenticate immediately - let ensure_authenticated() handle it
            # This prevents the server from crashing if LSF is temporarily unavailable
            logger.info("LSF MCP Server initialized (authentication will occur on first request)")

            # Run the server
            async with stdio_server() as (read_stream, write_stream):
                logger.info("LSF MCP Server is ready")
                await self.server.run(
                    read_stream,
                    write_stream,
                    self.server.create_initialization_options()
                )

        except Exception as e:
            logger.error(f"Server error: {str(e)}")
            raise
        finally:
            for alias, cluster in self._clusters.items():
                try:
                    await cluster.close()
                except Exception as e:
                    logger.error("Error during cleanup for cluster %s: %s", alias, e)
            logger.info("LSF MCP Server shutdown complete")


def main():
    """Main entry point."""
    try:
        server = LSFMCPServer()
        asyncio.run(server.run())
    except KeyboardInterrupt:
        logger.info("Server interrupted by user")
    except Exception as e:
        logger.error(f"Fatal error: {str(e)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
