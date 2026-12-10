"""
MCP Server Base Classes and Tool Envelope.

Provides the abstract interface that all MCP tool servers implement,
along with structured data classes for tool definitions and results.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

logger = logging.getLogger(__name__)


class ToolCategory(str, Enum):
    """Categorises tools for UI grouping and filtering."""
    GITHUB = "github"
    KUBERNETES = "kubernetes"
    ARGOCD = "argocd"
    POLICY = "policy"
    TERRAFORM = "terraform"
    CICD = "cicd"


@dataclass
class ToolParameter:
    """Schema for a single tool parameter."""
    name: str
    type: str  # "string", "integer", "boolean", "number", "array", "object"
    description: str
    required: bool = True
    enum: list[str] | None = None
    default: Any = None


@dataclass
class ToolDefinition:
    """
    Complete definition of a tool that the AI agent can invoke.
    Maps directly to a Gemini function declaration.
    """
    name: str
    description: str
    parameters: list[ToolParameter]
    is_mutating: bool = False
    category: ToolCategory = ToolCategory.POLICY

    def _build_parameter_schema(self, *, uppercase_types: bool) -> dict[str, Any]:
        """Build JSON Schema dict for tool parameters in Gemini or OpenAI casing."""
        properties: dict[str, Any] = {}
        required: list[str] = []
        for p in self.parameters:
            prop: dict[str, Any] = {
                "type": p.type.upper() if uppercase_types else p.type.lower(),
                "description": p.description,
            }
            if p.enum:
                prop["enum"] = p.enum
            properties[p.name] = prop
            if p.required:
                required.append(p.name)

        schema: dict[str, Any] = {
            "type": "OBJECT" if uppercase_types else "object",
            "properties": properties,
        }
        if required:
            schema["required"] = required
        return schema

    def to_gemini_declaration(self) -> dict:
        """Convert to the dict format expected by google-generativeai."""
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self._build_parameter_schema(uppercase_types=True),
        }

    def to_openai_declaration(self) -> dict:
        """Convert to OpenAI-compatible Chat Completions tool declaration (Groq/Ollama/xAI)."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self._build_parameter_schema(uppercase_types=False),
            },
        }


@dataclass
class ToolResult:
    """Envelope returned by every tool execution."""
    success: bool
    data: Any = None
    error: str | None = None

    def to_dict(self) -> dict:
        result: dict[str, Any] = {"success": self.success}
        if self.data is not None:
            result["data"] = self.data
        if self.error is not None:
            result["error"] = self.error
        return result


class MCPServerBase(ABC):
    """
    Abstract base class for all MCP tool servers.

    Each server:
    - Declares a list of tools it provides (with schemas and mutating flags).
    - Implements execute_tool() to dispatch a tool call by name.
    """

    @abstractmethod
    def list_tools(self) -> list[ToolDefinition]:
        """Return all tool definitions this server provides."""
        ...

    @abstractmethod
    async def execute_tool(
        self,
        tool_name: str,
        params: dict,
        ctx: dict | None = None,
    ) -> ToolResult:
        """Execute a named tool with the given parameters and optional execution context."""
        ...

    def is_available(self) -> bool:
        """Check whether this server is properly configured and ready."""
        return True
