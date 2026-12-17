"""聊天工具与 Studio 共用的提示词请求处理。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..arguments import as_bool
from ..clients.vision import VisionInterrogateClient
from .interrogate import reverse_prompt
from .prompt_db import PromptKnowledgeBase
from .prompt_optimizer import optimize_prompt


@dataclass(frozen=True)
class PromptService:
    """只保存插件级依赖，每次请求的参数均在方法内解析。"""

    vision: VisionInterrogateClient | None = None
    optimizer: VisionInterrogateClient | None = None
    kb: PromptKnowledgeBase | None = None
    use_rag: bool = True
    auto_sync_db: bool = False
    system_prompt: str = ""
    families: Any = None
    builder: Any = None
    profiles: Any = None
    comfy_client: Any = None
    character_lookup: Any = None
    recipe_store: Any = None

    async def optimize(self, data: dict[str, Any]) -> dict[str, Any]:
        idea = str(data.get("idea") or data.get("prompt") or "").strip()
        if not idea:
            raise ValueError("请提供要优化的画面想法或草稿（idea）。")
        style = str(data.get("style") or "auto").strip().lower()
        if style not in {"auto", "danbooru", "natural"}:
            raise ValueError("style 仅支持 auto、danbooru 或 natural。")
        language = str(data.get("language") or "auto").strip().lower()
        if language not in {"en", "zh", "cn"}:
            language = "auto"
        client = self.optimizer if self.optimizer and self.optimizer.is_configured() else self.vision
        return await optimize_prompt(
            idea=idea,
            style=style,
            language=language,
            model_family=str(data.get("model_family") or "").strip(),
            trigger_words=str(data.get("trigger_words") or "").strip(),
            artist_hint=str(data.get("artist_hint") or "").strip(),
            aspect_hint=str(data.get("aspect_hint") or "").strip(),
            focus=str(data.get("focus") or "").strip(),
            loras=data.get("loras"),
            recipe=str(data.get("recipe") or "").strip(),
            use_rag=as_bool(data.get("use_rag"), default=self.use_rag),
            auto_sync_kb=self.auto_sync_db,
            recipe_store=self.recipe_store,
            families=self.families,
            builder=self.builder,
            profiles=self.profiles,
            comfy_client=self.comfy_client,
            character_lookup=self.character_lookup,
            client=client,
            kb=self.kb,
            system_prompt_override=self.system_prompt,
        )

    async def reverse(
        self, data: dict[str, Any], image_path: str | Path, image_bytes: bytes,
    ) -> dict[str, Any]:
        style = str(data.get("style") or "auto").strip().lower()
        if str(data.get("mode") or "").strip().lower() == "critique":
            style = "critique"
        if style not in {"auto", "danbooru", "natural", "critique"}:
            raise ValueError("style 仅支持 auto、danbooru、natural 或 critique。")
        return await reverse_prompt(
            image_path=image_path,
            image_bytes=image_bytes,
            style=style,
            model_family=str(data.get("model_family") or "").strip(),
            focus=str(data.get("focus") or "").strip(),
            read_metadata=style != "critique" and as_bool(data.get("read_metadata"), default=True),
            families=self.families,
            vision=self.vision,
        )
