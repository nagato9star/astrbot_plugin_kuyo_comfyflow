"""供插件入口注册的 LLM 工具（v2.16 8 工具精简面 + 向后兼容导出）。"""

from . import formatters
from .assets import ComfyuiAssetsTool
from .diagnostics import (
    ComfyuiFreeMemoryTool,
    ComfyuiSystemStatsTool,
    ComfyuiUploadFileTool,
    ComfyuiValidateWorkflowTool,
)
from .draw import ComfyuiDrawTool
from .edit import ComfyuiEditTool
from .interrogate import ComfyuiPromptTool, ComfyuiReversePromptTool
from .jobs import ComfyuiJobTool
from .recipes import ComfyuiRecipeDrawTool, ComfyuiRecipeTool
from .reference import ComfyuiCivitaiSearchTool, ComfyuiLookupTool
from .server import ComfyuiServerTool
from .tags import ComfyuiTagsTool

__all__ = [
    # Primary v2.16 8-tool surface
    "ComfyuiDrawTool",
    "ComfyuiEditTool",
    "ComfyuiPromptTool",
    "ComfyuiAssetsTool",
    "ComfyuiTagsTool",
    "ComfyuiRecipeTool",
    "ComfyuiJobTool",
    "ComfyuiServerTool",
    # Shared response/error/schema contract
    "formatters",
    # Backward-compatible aliases & shims
    "ComfyuiReversePromptTool",
    "ComfyuiRecipeDrawTool",
    "ComfyuiLookupTool",
    "ComfyuiCivitaiSearchTool",
    "ComfyuiSystemStatsTool",
    "ComfyuiFreeMemoryTool",
    "ComfyuiValidateWorkflowTool",
    "ComfyuiUploadFileTool",
]
