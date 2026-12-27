# -*- coding: utf-8 -*-
"""提示词优化子代理与本地二次元 RAG 词库测试。"""

from __future__ import annotations

import asyncio
import json

try:
    import pytest

    pytestmark = pytest.mark.asyncio
except ImportError:
    pass
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

import smoke_test  # noqa: F401 - installs AstrBot stubs when absent
from comfyflow.clients.vision import VisionInterrogateClient
from comfyflow.resources.prompt_db import PromptKnowledgeBase, clean_nai_syntax, init_schema
from comfyflow.resources.prompt_service import PromptService
from comfyflow.resources.prompt_guides import build_prompt_guide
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

            assert res["injected"]["craft_segments"] == ["core", "light"]
            assert "冷暖光" in seen_bodies[-1]["messages"][0]["content"]
            custom = await optimize_prompt(
                idea="双人逆光", model_family="anima", families=families, client=client,
                kb=kb, system_prompt_override="Custom rules",
            )
            assert seen_bodies[-1]["messages"][0]["content"] == "Custom rules"
            assert not custom["injected"]["guide"]
            assert custom["injected"]["guide_segments"] == custom["injected"]["craft_segments"] == []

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
            store = RecipeStore(root)
            builder = WorkflowBuilder(Path(__file__).resolve().parents[1])
            service = PromptService(
                vision=client, optimizer=VisionInterrogateClient(), kb=kb, families=families,
                builder=builder, recipe_store=store,
            )
            tool = ComfyuiReversePromptTool(prompt_service=service, output_dir=root)
            assert tool.prompt_service is service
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
            opt_env = json.loads(text_out)
            assert opt_env["ok"] is True and opt_env["kind"] == "prompt_optimize"
            assert "silver hair" in opt_env["item"]["positive"]
            assert "审阅" in str(opt_env.get("hint") or "")
            ctx_inj = opt_env["item"].get("context_injected") or {}
            assert ctx_inj.get("rag_hits") or ctx_inj.get("rag_status")

            assert "Prompt Craft" in seen_bodies[-1]["messages"][0]["content"]

            # 4) Studio API routes: optimize + db stats + db search
            studio = webapi_module.StudioApi(
                client=SimpleNamespace(),
                builder=builder,
                store=store,
                output_dir=root,
                shared={},
                families=families,
                prompt_service=service,
            )
            body = {"idea": "下雪天少女", "focus": "玻璃倒影", "model_family": "anima", "trigger_words": "femme soeur"}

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
                assert op_payload["injected"]["craft_segments"] == ["core", "optics"]
                assert "雨痕附着玻璃" in seen_bodies[-1]["messages"][0]["content"]
                assert studio.prompt_service is tool.prompt_service
                body["use_rag"] = "false"
                await tool.call(ctx, mode="optimize", **body)
                tool_messages = seen_bodies[-1]["messages"]
                status, payload = await studio.optimize_prompt_api()
                assert status == 200 and payload["injected"]["rag_status"] == "disabled"
                assert seen_bodies[-1]["messages"] == tool_messages
                count = len(seen_bodies)
                body["style"] = "critique"
                status, payload = await studio.optimize_prompt_api()
                assert status == 400 and payload["error"] in await tool.call(ctx, mode="optimize", **body)
                assert len(seen_bodies) == count
        finally:
            await client.close()

    print("  optimize direct cloud API + tool + Studio API OK")


async def test_rich_injection_and_kb_mirror_autobuild():
    import comfyflow.resources.prompt_db as prompt_db_mod

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        workflows_dir = root / "workflows"
        workflows_dir.mkdir(parents=True, exist_ok=True)
        wf = {
            "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "moss_base_turbo_v1_int8_convrot.safetensors"}},
            "2": {"class_type": "Power Lora Loader (rgthree)", "inputs": {
                "lora_1": {"on": True, "lora": "Moss\\加速\\moss_sft_turbo_v1_comfy_fused_qkv.safetensors", "strength": 1.0},
            }},
            "3": {"class_type": "CR Prompt Text", "inputs": {"prompt": ""}},
            "4": {"class_type": "CLIPTextEncode", "inputs": {"text": "3d, blurry, watermark"}},
            "5": {"class_type": "KSampler", "inputs": {"steps": 10, "cfg": 1.0, "sampler_name": "euler", "scheduler": "simple"}},
        }
        (workflows_dir / "moss_turbo.json").write_text(json.dumps(wf), encoding="utf-8")

        from comfyflow.clients.comfyui import ComfyUIClient
        from comfyflow.resources.characters import CharacterTagLookup
        from comfyflow.workflows.registry import WorkflowProfileStore

        comfy_client = ComfyUIClient(host="comfy", port=8188, cache_file=root / "cache.json")
        comfy_client._memory_cache = {
            "resources": {
                "lora_meta": {
                    "Moss\\加速\\moss_sft_turbo_v1_comfy_fused_qkv.safetensors": {
                        "notes": "Acceleration LoRA for MOSS SFT at strength 1.0, 8-10 steps.",
                    },
                    "Moss\\质感\\cool_stocking.safetensors": {
                        "trigger_words": ["@cool color"],
                        "notes": "Use with delicate stocking fiber texture.",
                    },
                }
            }
        }
        builder = WorkflowBuilder(Path(__file__).resolve().parents[1], custom_dir=workflows_dir)
        profiles = WorkflowProfileStore(root / "profiles.json")
        families = ModelFamilyRegistry([
            {"name": "moss", "workflow": "moss_turbo", "prompt_style": "natural", "description": "高画质自然语言二次元与摄影"}
        ])

        class StubCharLookup(CharacterTagLookup):
            pass

        koishi_names = root / "koishi_names.json"
        koishi_names.write_text(json.dumps({"komeiji_koishi": {"zh_hans": "古明地恋"}}), encoding="utf-8")
        char_lookup = StubCharLookup(root / "char_cache", enabled=False, names_file=str(koishi_names), reference_url="https://animadex.net")
        char_lookup.details["komeiji_koishi"] = {
            "reference_url": "https://animadex.net",
            "saved_at": 9999999999.0,
            "wiki_enriched": True,
            "appearance_source": "AnimaDex + Danbooru 角色 Wiki",
            "appearance_tags": ["disembodied linked eye", "green hair", "green eyes", "heart of string"],
            "appearance_summary": "Her third eye is closed and tied in a heart of string.",
            "copyright": "touhou",
        }
        await char_lookup._load_names(allow_download=False)

        captured: list[dict] = []

        def llm_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured.append(body)
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps({
                    "trigger": "@cool color",
                    "artist": "",
                    "positive": "2D anime illustration, cool moonlight, komeiji koishi in a bunny suit with closed disembodied eye on chest",
                    "negative": "",
                    "size": "portrait",
                })}}]},
            )

        client = VisionInterrogateClient(
            api_base="https://api.deepseek.com/v1",
            api_key="sk-test",
            api_model="deepseek-chat",
            retry_delay=0.01,
        )
        client._http = httpx.AsyncClient(transport=httpx.MockTransport(llm_handler))
        try:
            tool = ComfyuiReversePromptTool(
                vision=client,
                prompt_kb=PromptKnowledgeBase(root / "kb_data"),
                output_dir=root,
                shared={},
                families=families,
                builder=builder,
                profiles=profiles,
                comfy_client=comfy_client,
                character_lookup=char_lookup,
            )
            out = await tool.call(
                None,
                mode="optimize",
                idea="画个兔女郎古明地恋",
                model_family="moss",
                loras=["Moss\\质感\\cool_stocking.safetensors"],
                use_rag=False,
            )
            sys_msg = captured[-1]["messages"][0]["content"]
            user_msg = captured[-1]["messages"][1]["content"]
            assert "Model Family Practical Guide" in sys_msg and "<|style_and_camera|>" in sys_msg
            assert "moss_base_turbo_v1_int8_convrot.safetensors" in user_msg
            assert "Workflow Built-in LoRA" in user_msg and "moss_sft_turbo_v1_comfy_fused_qkv" in user_msg
            assert "Requested Active LoRA" in user_msg and "@cool color" in user_msg and "delicate stocking fiber texture" in user_msg
            assert "komeiji_koishi" in user_msg and "third eye is closed" in user_msg and "而非长在额头上" in user_msg
            out_env = json.loads(out)
            assert out_env["ok"] is True and out_env["kind"] == "prompt_optimize"
            assert out_env["item"].get("engine") == "moss"
            inj = out_env["item"].get("context_injected") or {}
            assert inj.get("guide") is True
            assert inj.get("workflow") == "moss_turbo" and "moss_base_turbo_v1_int8_convrot.safetensors" in str(inj.get("base_model") or "")
            assert "komeiji_koishi" in (inj.get("characters") or [])
        finally:
            await client.close()
            await comfy_client.close()
            await char_lookup.close()

        # Self-building DB with GitHub mirror fallback (offline MockTransport)
        seen_urls: list[str] = []

        def kb_handler(req: httpx.Request) -> httpx.Response:
            seen_urls.append(str(req.url))
            if req.url.host == "raw.githubusercontent.com":
                return httpx.Response(503)
            if "Anima2B_Artist_Index_59k.txt" in req.url.path:
                return httpx.Response(200, text="@ciloranko\n@ask\\(askzy\\)\n")
            if "danbooru.csv" in req.url.path:
                return httpx.Response(200, text="1girl,0,999999,\ndisembodied_linked_eye,0,12000,third eye\n")
            return httpx.Response(200, json={"entries": [{"title": "逆光", "tags": "backlighting, rim_light", "path": ["光影"]}]})

        orig_client_cls = prompt_db_mod.httpx.Client
        prompt_db_mod.httpx.Client = lambda **kw: orig_client_cls(transport=httpx.MockTransport(kb_handler), **{k: v for k, v in kw.items() if k != "transport"})
        try:
            kb = PromptKnowledgeBase(root / "auto_kb")
            assert not kb.exists()
            st = await kb.ensure_ready()
            assert st["ready"] is True and st["artists"] == 2 and st["tags"] == 2 and st["lexicon"] >= 1
            assert any("cdn.jsdelivr.net" in u for u in seen_urls)
            assert kb.exists()
        finally:
            prompt_db_mod.httpx.Client = orig_client_cls

    print("  rich guide/workflow/LoRA/character injection + mirror self-build KB OK")


def test_prompt_craft_guides():
    for engine in ("anima", "moss", "sdxl_booru", "flux", "natural_en", "natural_zh"):
        simple, _, keys = build_prompt_guide(engine, idea="quiet cafe")
        assert keys == ("core",) and len(simple) <= 4000
        rich, _, keys = build_prompt_guide(
            engine, idea="双人四格漫画海报，标题“出发”，奔跑", focus="玻璃倒影",
        )
        assert keys == ("core", "optics", "panels", "type")
        assert "雨痕附着玻璃" in rich and "雨痕附着玻璃" not in simple
        assert len(rich) <= 7200
    for idea, topic in (
        ("双人", "cast"), ("奔跑", "motion"), ("金属", "material"),
        ("逆光", "light"), ("空景", "scale"), ("强透视", "camera"),
    ):
        assert build_prompt_guide("flux", idea=idea)[2] == ("core", topic)
    assert build_prompt_guide("anima", idea="山谷", aspect_hint="21:9")[2] == ("core", "camera")
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        (base / "flux-prompting.md").write_text("local guide", encoding="utf8")
        assert build_prompt_guide("flux", base, idea="倒影") == ("local guide", ("core", "blocks", "director"), ())
    print("  Prompt Craft topics, budget and custom references OK")


async def main():
    print("Running prompt optimizer tests...")
    test_prompt_kb_search_and_rag()
    test_engine_resolution()
    test_prompt_craft_guides()
    await test_optimize_direct_cloud_api_and_tool()
    await test_rich_injection_and_kb_mirror_autobuild()
    print("All prompt optimizer tests passed!")


if __name__ == "__main__":
    asyncio.run(main())
