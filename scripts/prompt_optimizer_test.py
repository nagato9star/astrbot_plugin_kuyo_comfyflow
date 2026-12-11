# -*- coding: utf-8 -*-
"""提示词优化子代理与本地二次元 RAG 词库测试。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

import smoke_test  # noqa: F401 - installs AstrBot stubs when absent
from comfyflow.clients.vision import VisionInterrogateClient
from comfyflow.resources.prompt_db import PromptKnowledgeBase, clean_nai_syntax, init_schema
from comfyflow.resources.prompt_optimizer import (
    format_optimize_prompt_result,
    optimize_prompt,
    resolve_optimizer_engine,
)
from comfyflow.storage.recipes import RecipeStore
from comfyflow.studio import api as webapi_module
from comfyflow.tools import ComfyuiReversePromptTool
from comfyflow.workflows.builder import WorkflowBuilder
from comfyflow.workflows.registry import ModelFamilyRegistry


def _seed_kb(db_path: Path) -> PromptKnowledgeBase:
    kb = PromptKnowledgeBase(db_path.parent, custom_db_path=str(db_path))
    conn = sqlite3.connect(str(db_path))
    try:
        init_schema(conn)
        conn.execute(
            "INSERT INTO artists(tag, name_plain, rank_order) VALUES (?, ?, ?)",
            ("@ciloranko", "ciloranko", 1),
        )
        conn.execute(
            "INSERT INTO tags(tag, tag_spaced, category, post_count, aliases) VALUES (?, ?, ?, ?, ?)",
            ("snowing", "snowing", 0, 120000, "snow"),
        )
        conn.execute("INSERT INTO tags_fts(tags_fts) VALUES('rebuild')")
        conn.execute(
            "INSERT INTO lexicon(codex, zh, tags, note, path, negative, rating) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("raven", "下雪天", "1.2::snowing::, {{winter}}, breath_vapor", "", "环境/天气", "", "g"),
        )
        conn.execute(
            "INSERT INTO lexicon(codex, zh, tags, note, path, negative, rating) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("composition_style", "逆光", "backlighting, rim_light", "", "光影", "", "g"),
        )
        conn.commit()
    finally:
        conn.close()
    return kb


def test_prompt_kb_search_and_rag():
    assert clean_nai_syntax("1.2::snowing::, {{winter}}") == "snowing, winter"
    with tempfile.TemporaryDirectory() as tmp:
        kb = _seed_kb(Path(tmp) / "studio.db")
        st = kb.stats()
        assert st["ready"] is True
        assert st["artists"] == 1
        assert st["tags"] == 1
        assert st["lexicon"] == 2

        rag = kb.rag_lookup("下雪天 逆光 snow")
        assert any("snowing, winter, breath vapor" in item["tags"] for item in rag["lexicon"])
        assert any("backlighting, rim light" in item["tags"] for item in rag["lexicon"])
        assert any(item["tag"] == "snowing" for item in rag["tags"])

        searched = kb.search("ciloranko", scope="artists")
        assert len(searched["artists"]) == 1
        assert searched["artists"][0]["tag"] == "@ciloranko"
    print("  prompt_kb search + RAG OK")


def test_engine_resolution():
    families = ModelFamilyRegistry([
        {"name": "anima", "workflow": "anima-v3", "prompt_style": "danbooru"},
        {"name": "moss", "workflow": "moss-v1", "prompt_style": "natural"},
        {"name": "qwen", "workflow": "qwen-v1", "prompt_style": "natural"},
        {"name": "krea2", "workflow": "krea2-v1", "prompt_style": "natural"},
    ])
    assert resolve_optimizer_engine(model_family="anima", families=families) == "anima"
    assert resolve_optimizer_engine(model_family="moss", families=families) == "moss"
    assert resolve_optimizer_engine(model_family="qwen", families=families) == "natural_zh"
    assert resolve_optimizer_engine(model_family="krea2", families=families) == "natural_en"
    print("  engine resolution OK")


async def test_optimize_direct_cloud_api_and_tool():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        kb = _seed_kb(root / "studio.db")
        seen_bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_bodies.append(body)
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "trigger": "femme soeur",
                                        "artist": "@unrequested_artist",
                                        "positive": (
                                            "1girl, solo, best quality, masterpiece, beautiful face, "
                                            "silver_hair, red scarf, cowboy shot, looking back, "
                                            "snowing, backlighting, rim_light, night bus stop"
                                        ),
                                        "negative": "3d, realistic, photo",
                                        "size": "portrait",
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        }
                    ]
                },
            )

        client = VisionInterrogateClient(
            api_base="https://api.deepseek.com/v1",
            api_key="sk-test",
            api_model="deepseek-chat",
            thinking_effort="low",
            retry_delay=0.01,
        )
        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        families = ModelFamilyRegistry([
            {"name": "anima", "workflow": "anima-v3", "prompt_style": "danbooru"},
            {"name": "moss", "workflow": "moss-v1", "prompt_style": "natural"},
        ])

        try:
            # 1) Direct optimize_prompt: strips buzzwords, preserves triggers, blocks unrequested artist overwrite
            res = await optimize_prompt(
                idea="下雪天在公交站等车的银发少女，逆光",
                model_family="anima",
                trigger_words="femme soeur",
                families=families,
                client=client,
                kb=kb,
            )
            assert res["engine"] == "anima"
            assert res["backend"] == "direct:deepseek-chat"
            assert "best quality" not in res["positive"]
            assert "masterpiece" not in res["positive"]
            assert "beautiful face" not in res["positive"]
            assert "silver hair" in res["positive"]
            assert "rim light" in res["positive"]
            assert res["trigger"] == "femme soeur"
            assert res["artist"] == ""  # 未要求换画师时严守底味
            assert res["size"] == "portrait"
            assert "snowing, winter, breath vapor" in seen_bodies[-1]["messages"][1]["content"]

            # 2) Explicit artist_hint allows artist output
            res_artist = await optimize_prompt(
                idea="下雪天少女",
                model_family="anima",
                artist_hint="@ciloranko",
                families=families,
                client=client,
                kb=kb,
            )
            assert res_artist["artist"] == "@unrequested_artist"

            # 3) Fused ComfyuiReversePromptTool in mode="optimize" (and auto with idea)
            tool = ComfyuiReversePromptTool(
                vision=client,
                prompt_kb=kb,
                output_dir=root,
                shared={},
                families=families,
            )
            tool.refresh_schema()
            ctx = SimpleNamespace(
                context=SimpleNamespace(
                    event=SimpleNamespace(
                        unified_msg_origin="chat:1",
                        message_obj=SimpleNamespace(message=[]),
                    )
                )
            )
            text_out = await tool.call(
                ctx,
                idea="下雪天等车的少女",
                model_family="anima",
                trigger_words="femme soeur",
            )
            assert "【提示词优化结果】" in text_out
            assert "silver hair" in text_out
            assert "请先审阅以上优化结果" in text_out
            assert "本地二次元词库命中" in text_out

            # 4) Studio API routes: optimize + db stats + db search
            store = RecipeStore(root)
            builder = WorkflowBuilder(Path(__file__).resolve().parents[1])
            studio = webapi_module.StudioApi(
                client=SimpleNamespace(),
                builder=builder,
                store=store,
                output_dir=root,
                shared={},
                families=families,
                vision_client=client,
                prompt_kb=kb,
            )
            body = {"idea": "下雪天少女", "model_family": "anima", "trigger_words": "femme soeur"}

            async def fake_body():
                return dict(body)

            with patch.object(webapi_module, "_body", fake_body), \
                 patch.object(webapi_module, "_json", lambda payload, status=200: (status, payload)), \
                 patch.object(webapi_module, "_query", lambda key: {"q": "下雪", "scope": "lexicon", "limit": "5"}.get(key, "")):
                st_code, st_payload = await studio.prompt_db_stats()
                assert st_code == 200 and st_payload["ready"] is True and st_payload["lexicon"] == 2

                sr_code, sr_payload = await studio.prompt_db_search()
                assert sr_code == 200 and len(sr_payload["lexicon"]) == 1

                op_code, op_payload = await studio.optimize_prompt_api()
                assert op_code == 200 and op_payload["ok"] is True
                assert "silver hair" in op_payload["positive"]
        finally:
            await client.close()

    print("  optimize direct cloud API + tool + Studio API OK")


async def main():
    print("Running prompt optimizer tests...")
    test_prompt_kb_search_and_rag()
    test_engine_resolution()
    await test_optimize_direct_cloud_api_and_tool()
    print("All prompt optimizer tests passed!")


if __name__ == "__main__":
    asyncio.run(main())
