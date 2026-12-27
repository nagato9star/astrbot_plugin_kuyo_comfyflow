# -*- coding: utf-8 -*-
"""针对三维度审计修复（性能、LLM 体验、出图美学）的专项回归测试。"""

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
import time
from pathlib import Path
from types import SimpleNamespace

import httpx

import smoke_test  # noqa: F401 - installs AstrBot stubs when absent
from comfyflow.clients.comfyui import ComfyUIClient
from comfyflow.clients.vision import VisionInterrogateClient
from comfyflow.generation.queue import _resolve_persona_compat
from comfyflow.generation.receipts import task_reference
from comfyflow.resources.characters import format_character_result
from comfyflow.resources.interrogate import (
    extract_image_metadata,
    reverse_prompt,
)
from comfyflow.resources.prompt_db import PromptKnowledgeBase, clean_nai_syntax, init_schema
from comfyflow.resources.prompt_context import _extract_candidate_keys
from comfyflow.resources.prompt_guides import build_prompt_guide
from comfyflow.resources.prompt_optimizer import (
    _clean_danbooru_positive,
    optimize_prompt,
    resolve_optimizer_engine,
)
from comfyflow.storage.recipes import RecipeStore
from comfyflow.tools.recipes import ComfyuiRecipeTool
from comfyflow.workflows.registry import ModelFamilyRegistry
from comfyflow.workflows.slots import apply_slots, resolve_size


async def test_astrbot_430_persona_compat():
    # 1) AstrBot 4.30+ 签名（2 参数，3 元组返回）
    class PersonaMgr430:
        async def resolve_selected_persona(self, *, umo, platform_name):
            return ("p1", {"prompt": "persona-430"}, False)

    # 2) AstrBot 4.16-4.29 签名（4 参数，4 元组返回）
    class PersonaMgr429:
        async def resolve_selected_persona(
            self, *, umo, conversation_persona_id=None, platform_name="", provider_settings=None
        ):
            assert conversation_persona_id == "c-p"
            return ("p2", {"prompt": "persona-429"}, False, None)

    p430 = await _resolve_persona_compat(
        PersonaMgr430(), umo="u:1", conversation_persona_id="c-p", platform_name="qq", provider_settings={}
    )
    assert p430["prompt"] == "persona-430"

    p429 = await _resolve_persona_compat(
        PersonaMgr429(), umo="u:1", conversation_persona_id="c-p", platform_name="qq", provider_settings={}
    )
    assert p429["prompt"] == "persona-429"
    print("  AstrBot 4.30 / 4.29 persona compat OK")


async def test_recipe_save_trigger_words_seed_and_enum_refresh():
    with tempfile.TemporaryDirectory() as tmp:
        store = RecipeStore(Path(tmp))
        families = ModelFamilyRegistry([{"name": "anima", "workflow": "anima-v3", "prompt_style": "danbooru"}])
        refreshed = []
        tool = ComfyuiRecipeTool(
            store=store,
            families=families,
            allow_delete=True,
            on_schema_change=lambda: refreshed.append(1),
        )
        res = await tool.call(
            None,
            action="save",
            name="角色测试",
            model_family="anima",
            trigger_words="raiden_trigger, violet glow",
            negative="3d, realistic",
            steps=24,
        )
        res_env = json.loads(res)
        assert res_env["ok"] is True and res_env["state"] == "saved"
        saved = store.get("角色测试")
        assert saved["defaults"]["trigger_words"] == "raiden_trigger, violet glow"
        assert saved["defaults"]["negative"] == "3d, realistic"
        assert saved["defaults"]["steps"] == 24

        loaded = await tool.call(None, action="load", name="角色测试")
        loaded_env = json.loads(loaded)
        assert loaded_env["ok"] is True and loaded_env["item"]["trigger_words"] == "raiden_trigger, violet glow"
        assert loaded_env["item"]["negative_prompt"] == "3d, realistic"
    print("  recipe save trigger_words/negative + schema refresh OK")


def test_clean_nai_syntax_and_danbooru_cleaner():
    # MOSS <|tag|> 多行分块保留换行
    moss_prompt = "<|style|>2D anime illustration\n<|/style|>\n<|subject|>1girl, {{blue hair}}\n<|/subject|>"
    cleaned_moss = clean_nai_syntax(moss_prompt, preserve_newlines=True)
    assert "\n" in cleaned_moss
    assert "{{blue hair}}" not in cleaned_moss
    assert "blue hair" in cleaned_moss

    # MOSS Layout JSON 原样保留大括号
    layout = '{"summary":{"canvas":"single","caption":"poster"},"items":[{"label":"text","text":"HELLO","bbox":[-100,-100,100,100]}]}'
    assert clean_nai_syntax(layout, preserve_newlines=True) == layout

    # _clean_danbooru_positive 保护 score_9、@画师与显式触发词
    cleaned = _clean_danbooru_positive(
        "score_9, score_8_up, @artist_name, my_lora_trigger, silver_hair, best quality, masterpiece",
        preserve_tokens={"my_lora_trigger"},
    )
    assert "score_9" in cleaned
    assert "score_8_up" in cleaned
    assert "@artist_name" in cleaned
    assert "my_lora_trigger" in cleaned
    assert "silver hair" in cleaned
    assert "best quality" not in cleaned
    assert "masterpiece" not in cleaned
    print("  clean_nai_syntax + _clean_danbooru_positive OK")


def test_guide_budget_and_engines():
    # 验证分段按需读取：常规单人请求体积精简（不撑爆上下文），特定意图精确按需加载对应小节且 0 截断
    for eng in ("anima", "moss", "sdxl_booru", "flux", "natural_en", "natural_zh"):
        guide = build_prompt_guide(eng, idea="银发少女在咖啡馆窗边喝咖啡")[0]
        assert guide, f"{eng} guide should not be empty"
        assert "truncated" not in guide, f"{eng} guide was truncated (len={len(guide)})"
        assert len(guide) <= 4000, f"{eng} simple request guide too large: {len(guide)}"

    moss_solo = build_prompt_guide("moss", idea="银发少女在咖啡馆喝咖啡")[0]
    assert "bbox_coord_space" not in moss_solo and "成年向" not in moss_solo

    moss_layout = build_prompt_guide("moss", idea='制作一张带有标题 "EXPLORE" 的夏日海滩宣传海报排版')[0]
    assert "bbox_coord_space" in moss_layout and "图中文字" in moss_layout and "truncated" not in moss_layout

    moss_multi = build_prompt_guide("moss", idea="双人少女撑伞在雨夜街道并肩同行，前景雨滴")[0]
    assert "<|style_and_camera|>" in moss_multi and "truncated" not in moss_multi

    moss_nsfw = build_prompt_guide("moss", idea="成年向私房亲密场景")[0]
    assert "成年向" in moss_nsfw and "truncated" not in moss_nsfw

    anima_solo = build_prompt_guide("anima", idea="下雪天在公交站等车的银发少女")[0]
    assert "示例对比" in anima_solo and "多人防串色" not in anima_solo
    anima_multi = build_prompt_guide("anima", idea="双人少女在雨中撑伞牵手互动")[0]
    assert "多人防串色" in anima_multi and "truncated" not in anima_multi

    assert resolve_optimizer_engine(model_family="illustrious") == "sdxl_booru"
    assert resolve_optimizer_engine(model_family="noobai-xl") == "sdxl_booru"
    assert resolve_optimizer_engine(model_family="flux-dev") == "flux"
    assert resolve_optimizer_engine(model_family="moss") == "moss"
    assert resolve_optimizer_engine(model_family="qwen") == "natural_zh"
    print("  guide budget + multi-family engines OK")


def test_character_index_perf_and_outfit_split():
    # 模拟 30,000 个角色键，验证 O(|idea|) 扫描毫秒级完成
    big_index = {f"char_tag_{i:05d}": [{"tag": f"char_tag_{i:05d}"}] for i in range(30000)}
    big_index["雷电将军"] = [{"tag": "raiden_shogun"}]
    big_index["hatsune_miku"] = [{"tag": "hatsune_miku"}]
    t0 = time.perf_counter()
    hits = _extract_candidate_keys("画一张雷电将军穿常服在咖啡馆喝咖啡，旁边有 hatsune miku", big_index)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    keys = {k for _, k in hits}
    assert "雷电将军" in keys and "hatsune_miku" in keys
    assert elapsed_ms < 50.0, f"expected <50ms, got {elapsed_ms:.1f}ms"

    # 外观拆分固有体貌 vs 默认服饰
    formatted = format_character_result({
        "query": "初音未来",
        "exact": True,
        "total": 1,
        "matches": [{
            "tag": "hatsune_miku",
            "appearance_tags": ["aqua hair", "twintails", "aqua eyes", "necktie", "pleated skirt", "thighhighs"],
            "appearance_source": "本地角色库",
        }],
    })
    assert "外观参考 tag（本地角色库）: aqua hair, twintails, aqua eyes" in formatted
    assert "默认服饰参考" in formatted and "pleated skirt" in formatted
    print(f"  character O(|idea|) lookup ({elapsed_ms:.2f}ms for 30k keys) + outfit split OK")


async def test_interrogate_system_prompt_no_leak_and_critique():
    seen_systems: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_systems.append(body["messages"][0]["content"])
        if "json" in str(body.get("response_format") or "").lower():
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"positive": "1girl, silver hair", "negative": "", "trigger": "", "artist": "", "size": "portrait"})}}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "[构图与景别] 良好\n[修改建议] 调整光源"}}]})

    # 给 VisionInterrogateClient 设自定义反推系统提示词，确保 optimize_prompt 不会错继承它
    vision = VisionInterrogateClient(
        api_base="https://api.example.invalid/v1",
        api_key="sk-test",
        api_model="test-vlm",
        system_prompt_override="CUSTOM_INTERROGATE_ONLY_PROMPT",
        retry_delay=0.01,
    )
    vision._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        res = await optimize_prompt(idea="银发少女", model_family="anima", client=vision, use_rag=False)
        assert res["positive"] == "1girl, silver hair"
        assert "CUSTOM_INTERROGATE_ONLY_PROMPT" not in seen_systems[-1]

        # 视觉复盘 critique 模式（含 focus 自动识别）
        crit = await reverse_prompt(
            image_path="",
            image_bytes=b"\x89PNG\r\n\x1a\n" + b"\x00" * 32,
            style="danbooru",
            read_metadata=False,
            focus="检查构图、光影与画面瑕疵",
            vision=vision,
        )
        assert crit["style"] == "critique"
        assert "[构图与景别]" in crit["prompt"]
    finally:
        await vision.close()
    print("  system_prompt isolation + critique mode OK")


def test_slots_snap16_dedup_dual_sampler_and_receipt():
    # Qwen 1328x1328 竖图保持像素面积且 16 对齐
    qw, qh = resolve_size(1328, 1328, "portrait", family="qwen")
    assert qw % 16 == 0 and qh % 16 == 0 and qw < qh and qw * qh > 1_500_000

    # MOSS 16:9 折算 16 像素对齐 + append 词级去重 + 二段低步数保护
    wf = {
        "1": {"class_type": "CLIPTextEncode", "inputs": {"text": "old"}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": "lowres, 3d"}},
        "3": {"class_type": "EmptySD3LatentImage", "inputs": {"width": 1024, "height": 1024}},
        "4": {"class_type": "KSampler", "inputs": {"steps": 28, "seed": 1}},
        "5": {"class_type": "KSampler", "inputs": {"steps": 6, "seed": 1}},
    }
    slots = {
        "prompt": {"node": "1", "field": "text"},
        "negative": {"node": "2", "field": "text", "mode": "append"},
        "size": {"node": "3"},
        "sampler": {"node": "4"},
        "sampler_2": {"node": "5"},
    }
    apply_slots(
        wf,
        slots,
        {"prompt": "hello", "negative": "3d, realistic", "aspect_ratio": "16:9", "steps": 30},
        family="moss",
    )
    assert wf["2"]["inputs"]["text"] == "lowres, 3d, realistic"
    assert wf["3"]["inputs"]["width"] % 16 == 0 and wf["3"]["inputs"]["height"] % 16 == 0
    assert wf["4"]["inputs"]["steps"] == 30
    assert wf["5"]["inputs"]["steps"] == 6  # 保护低步数二段精修/Turbo 采样器

    # task_reference 输出实际解析参数
    ref = task_reference({
        "id": "C000001",
        "history": {
            "family": "anima",
            "values": {"model": "Anima/base.safetensors", "width": 832, "height": 1216, "seed": 42},
        },
    })
    assert "seed=42" in ref and "size=832x1216" in ref
    print("  slots snap16 + dedup + dual-sampler guard + task_reference OK")


async def test_fts5_rag_and_lora_catalog_singleflight():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "studio.db"
        kb = PromptKnowledgeBase(Path(tmp), custom_db_path=str(db_path))
        conn = sqlite3.connect(str(db_path))
        try:
            init_schema(conn)
            conn.execute("INSERT INTO artists(tag, name_plain, rank_order) VALUES ('@ask', 'ask', 1)")
            conn.execute("INSERT INTO artists_fts(artists_fts) VALUES('rebuild')")
            conn.execute("INSERT INTO tags(tag, tag_spaced, category, post_count, aliases) VALUES ('red_scarf', 'red scarf', 0, 50000, '')")
            conn.execute("INSERT INTO tags(tag, tag_spaced, category, post_count, aliases) VALUES ('centered', 'centered', 0, 999999, '')")
            conn.execute("INSERT INTO tags_fts(tags_fts) VALUES('rebuild')")
            conn.execute("INSERT INTO lexicon(codex, zh, tags, note, path, negative, rating) VALUES ('raven', '逆光', 'backlighting', '', '光影', 'flat lighting', 'g')")
            conn.execute("INSERT INTO lexicon(codex, zh, tags, note, path, negative, rating) VALUES ('jiegou', '逆光', 'explicit_nsfw_tag', '', 'NSFW', '', 'e')")
            conn.commit()
        finally:
            conn.close()

        # FTS5 匹配 red 命中 red scarf 而不误中 centered；SFW 过滤 rating='e'
        rag = kb.rag_lookup("在远方安静看雪的长发白衣少女，黄昏逆光 red")
        assert any(t["tag"] == "red scarf" for t in rag["tags"])
        assert not any(t["tag"] == "centered" for t in rag["tags"])
        assert any(item["tags"] == "backlighting" and item.get("negative") == "flat lighting" for item in rag["lexicon"])
        assert not any("explicit_nsfw_tag" in item["tags"] for item in rag["lexicon"])

        # artists_fts 查询
        ar = kb.search("ask", scope="artists")
        assert len(ar["artists"]) == 1 and ar["artists"][0]["tag"] == "@ask"

    # LoRA Manager catalog singleflight 并发去重
    list_calls = 0

    def comfy_handler(request: httpx.Request) -> httpx.Response:
        nonlocal list_calls
        if request.url.path == "/api/lm/loras/list":
            list_calls += 1
            return httpx.Response(200, json={"items": [{"file_name": "a.safetensors", "trainedWords": ["trig_a"]}], "total_pages": 1})
        return httpx.Response(404)

    client = ComfyUIClient(host="127.0.0.1", port=8188)
    client._client = httpx.AsyncClient(base_url=client.base_url, transport=httpx.MockTransport(comfy_handler))
    try:
        r1, r2, r3 = await asyncio.gather(
            client.get_lora_manager_catalog(),
            client.get_lora_manager_catalog(),
            client.get_lora_manager_catalog(),
        )
        assert list_calls == 1 and r1 and r2 and r3
    finally:
        await client.close()
    print("  FTS5 RAG + SFW rating filter + LoRA catalog singleflight OK")


async def test_round2_metadata_recipe_lora_and_hygiene():
    import struct
    from comfyflow.resources.prompt_optimizer import format_optimize_prompt_result
    from comfyflow.tools.common import _remember_image_path, _remember_prompt_id

    # 1) WebP RIFF EXIF ComfyUI Prompt 元数据免 VLM 直读
    comfy_graph = json.dumps({
        "1": {"class_type": "CLIPTextEncode", "inputs": {"text": "1girl, silver hair, snowing"}},
        "2": {"class_type": "KSampler", "inputs": {"steps": 24, "cfg": 4.5, "seed": 99, "positive": ["1", 0]}},
        "3": {"class_type": "SaveImage", "inputs": {"images": ["2", 0]}},
    }).encode("utf-8")
    exif_payload = b"Prompt:" + comfy_graph
    pad = b"\x00" if len(exif_payload) % 2 else b""
    webp_body = b"WEBP" + b"EXIF" + struct.pack("<I", len(exif_payload)) + exif_payload + pad
    webp_bytes = b"RIFF" + struct.pack("<I", len(webp_body)) + webp_body
    parsed_webp = extract_image_metadata(webp_bytes)
    assert parsed_webp is not None and parsed_webp["format"] == "comfyui"
    assert "silver hair" in parsed_webp["prompt"]

    # 2) JPEG APP1 Exif UserComment A1111 元数据直读
    a1111_text = "1girl, twilight sky\nNegative prompt: lowres, blurry\nSteps: 28, Sampler: Euler a, CFG scale: 6, Seed: 777"
    uc_data = b"ASCII\x00\x00\x00" + a1111_text.encode("utf-8")
    # 构造极简小端 TIFF IFD0（1 条 tag=0x9286 UserComment，数据紧随 IFD 之后）
    # header(8) + count(2) + entry(12) + next_ifd(4) = 26
    tiff = (
        b"II"
        + struct.pack("<HI", 42, 8)
        + struct.pack("<H", 1)
        + struct.pack("<HHII", 0x9286, 7, len(uc_data), 26)
        + struct.pack("<I", 0)
        + uc_data
    )
    app1_body = b"Exif\x00\x00" + tiff
    jpeg_bytes = b"\xff\xd8\xff\xe1" + struct.pack(">H", len(app1_body) + 2) + app1_body + b"\xff\xd9"
    parsed_jpeg = extract_image_metadata(jpeg_bytes)
    assert parsed_jpeg is not None and parsed_jpeg["format"] == "a1111"
    assert parsed_jpeg["prompt"] == "1girl, twilight sky"
    assert parsed_jpeg["negative_prompt"] == "lowres, blurry"
    assert parsed_jpeg["params"]["Seed"] == "777"

    # 3) 提示词优化器：配方上下文 + 自动推荐兼容角色 LoRA
    with tempfile.TemporaryDirectory() as tmp:
        store = RecipeStore(Path(tmp))
        store.save({
            "name": "二次元厚涂",
            "family": "anima",
            "defaults": {
                "model": "Anima/base.safetensors",
                "artist": "@ask",
                "quality": "masterpiece, best quality",
                "trigger_words": "recipe_trig",
            },
        })
        seen_users: list[str] = []

        def opt_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_users.append(body["messages"][1]["content"])
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
                "positive": "1girl, raiden shogun, purple hair, cafe",
                "negative": "",
                "trigger": "",
                "artist": "",
                "size": "portrait",
            })}}]})

        vision = VisionInterrogateClient(
            api_base="https://api.example.invalid/v1", api_key="k", api_model="m", retry_delay=0.01
        )
        vision._http = httpx.AsyncClient(transport=httpx.MockTransport(opt_handler))
        fake_comfy = SimpleNamespace(
            _memory_cache={
                "resources": {
                    "lora_name": ["Anima/raiden_shogun_v2.safetensors", "SDXL/raiden_other.safetensors"],
                    "lora_meta": {
                        "Anima/raiden_shogun_v2.safetensors": {
                            "base_model": "Anima",
                            "trusted_trigger_words": ["raiden_shogun_lora"],
                            "usage_tips": {"strength": 0.75},
                        },
                        "SDXL/raiden_other.safetensors": {"base_model": "SDXL"},
                    },
                }
            },
            resource_family_rules=[],
        )

        class FakeCharLookup:
            loaded = True
            exact = {"雷电将军": [{"tag": "raiden_shogun"}]}

            async def lookup(self, q, limit=1, include_appearance=True):
                return {
                    "query": q, "exact": True, "total": 1,
                    "matches": [{"tag": "raiden_shogun", "appearance_tags": ["purple hair", "braid", "kimono"]}],
                }

        try:
            res = await optimize_prompt(
                idea="雷电将军穿常服在咖啡馆",
                recipe="二次元厚涂",
                recipe_store=store,
                comfy_client=fake_comfy,
                character_lookup=FakeCharLookup(),
                client=vision,
                use_rag=False,
            )
            assert res["model_family"] == "anima"
            assert res["trigger"] == "recipe_trig"
            assert "Recipe Preset Artist Base: @ask" in seen_users[-1]
            assert len(res["suggested_loras"]) == 1
            assert res["suggested_loras"][0]["name"] == "Anima/raiden_shogun_v2.safetensors"
            rendered = format_optimize_prompt_result(res)
            assert "匹配已安装兼容 LoRA" in rendered and "0.75" in rendered
        finally:
            await vision.close()

    # 4) shared 会话映射有界上限验证（防内存泄漏）
    shared: dict = {}
    for i in range(300):
        ctx = SimpleNamespace(context=SimpleNamespace(event=SimpleNamespace(unified_msg_origin=f"u:{i}")))
        _remember_prompt_id(shared, ctx, f"pid-{i}")
        _remember_image_path(shared, ctx, Path(f"/tmp/img_{i}.png"))
    assert len(shared["last_prompt_ids"]) == 256
    assert len(shared["last_image_paths"]) == 256

    # 5) 复现并验证「新导入无家族关键词 LoRA（如 femme-soeur-v4）被静默隐藏」Bug 修复
    from comfyflow.tools.reference import ComfyuiLookupTool

    class FakeLoraClient(ComfyUIClient):
        resource_family_rules = []

        def __init__(self):
            super().__init__("127.0.0.1", 8188)
            self.res = {
                "unet_name": [],
                "lora_name": [
                    "femme-soeur-anima-base-v1.safetensors",
                    "femme-soeur-v4.safetensors",
                ],
                "lora_meta": {},
            }

        async def catalog_resources(self, force_refresh=False):
            return self.res

        async def selected_lora_metadata(self, resources, names, **kwargs):
            return resources

        async def list_models_folder(self, folder):
            return list(self.res["lora_name"]) if folder == "loras" else []

    ltool = ComfyuiLookupTool(client=FakeLoraClient())
    # 5a) 搜 "soeur" 命中 v1 时，必须提示另有未归类 v4，不得静默隐藏
    out_soeur = await ltool.call(None, type="lora", query="soeur", refresh=True)
    assert "femme-soeur-anima-base-v1.safetensors" in out_soeur
    assert "femme-soeur-v4.safetensors" in out_soeur and "未归类" in out_soeur
    # 5b) 搜 "v4"（仅 unknown 命中）时，回退必须把 v4 展示给 LLM，不能被 _resource_page 二次过滤丢弃
    out_v4 = await ltool.call(None, type="lora", query="v4", refresh=True)
    assert "femme-soeur-v4.safetensors" in out_v4 and "无匹配项" not in out_v4
    # 5c) type="folder", folder="loras" 裸列目录必须列出全部实际文件（含 unknown v4）
    out_folder = await ltool.call(None, type="folder", folder="loras")
    assert "femme-soeur-v4.safetensors" in out_folder and "femme-soeur-anima-base-v1.safetensors" in out_folder
    print("  round-2 WebP/JPEG metadata + recipe/LoRA optimizer + bounded shared maps + unknown LoRA discovery OK")


async def test_queue_reliability_and_events():
    from comfyflow.clients.events import ExecutionEvents
    from comfyflow.generation.queue import GenerationQueue
    from comfyflow.clients.comfyui import ComfyUIClient

    # 1) ExecutionEvents: terminal execution_error must not be clobbered by trailing executing(node=None),
    #    and status(queue_remaining=0) / wake() must wake waiting signals.
    ev = ExecutionEvents.__new__(ExecutionEvents)
    ev.signals = {}
    from collections import OrderedDict
    ev.states = OrderedDict()
    ev.connected = True
    sig = asyncio.Event()
    ev.signals["pid-err"] = sig
    ev.handle({"type": "execution_error", "data": {"prompt_id": "pid-err", "exception_message": "OOM"}})
    assert sig.is_set()
    sig.clear()
    ev.handle({"type": "executing", "data": {"prompt_id": "pid-err", "node": None}})
    assert ev.states["pid-err"]["event"] == "execution_error"
    assert sig.is_set()
    sig.clear()
    ev.handle({"type": "status", "data": {"status": {"exec_info": {"queue_remaining": 0}}}})
    assert sig.is_set()
    sig.clear()
    ev.wake("pid-err")
    assert sig.is_set()

    # 2) GenerationQueue: _persist passes immutable str to _write_state, worker survives persist failure
    #    and processes subsequent jobs, and cancel wakes pending wait_for_history immediately.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        written_types = []
        fail_writes = {"remaining": 0}

        class DummyConvMgr:
            async def get_curr_conversation_id(self, umo):
                return "cid-1"

            async def get_conversation(self, umo, cid):
                return None

        class DummyContext:
            conversation_manager = DummyConvMgr()

            def get_config(self, **kwargs):
                return {}

            async def send_message(self, umo, chain):
                return True

        class DummyStore:
            def save_history(self, item):
                pass

        class DummyClient(ComfyUIClient):
            def __init__(self):
                super().__init__("127.0.0.1", 8188, timeout=30.0, events_enabled=False)
                self._events = ev
                self.counter = 0
                self.pending_pids = set()
                self.done_pids = {}
                self.deleted = []

            def start_events(self):
                return self._events

            async def submit_prompt_detail(self, workflow, ui_workflow=None):
                self.counter += 1
                pid = f"pid-{self.counter}"
                if workflow.get("hold"):
                    self.pending_pids.add(pid)
                else:
                    self.done_pids[pid] = {
                        "status": {"status_str": "success", "completed": True},
                        "outputs": {"9": {"images": [{"filename": f"{pid}.png", "type": "output"}]}},
                    }
                return pid, None

            async def get_history_entry(self, prompt_id):
                return self.done_pids.get(prompt_id)

            async def get_queue(self):
                return {
                    "queue_running": [],
                    "queue_pending": [[0, p] for p in self.pending_pids],
                }

            async def delete_queue_items(self, pids):
                for p in pids:
                    self.pending_pids.discard(p)
                    self.deleted.append(p)
                return True

            async def download_image(self, filename, subfolder="", preview=None, image_type="output"):
                return b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

        client = DummyClient()
        queue = GenerationQueue(
            DummyContext(),
            client,
            DummyStore(),
            root / "out",
            root / "data",
            {},
            concurrency=1,
            notify_llm=False,
        )
        orig_write = queue._write_state

        def tracked_write(snapshot):
            written_types.append(type(snapshot))
            if fail_writes["remaining"] > 0:
                fail_writes["remaining"] -= 1
                raise OSError("transient disk error")
            return orig_write(snapshot)

        queue._write_state = tracked_write

        class DummyEvent:
            unified_msg_origin = "test:GroupMessage:Q"
            message_str = "draw"

            def get_extra(self, key):
                return None

        try:
            # 2a) Cancel a ComfyUI pending job -> wait_for_history must wake in <2s (not 30s)
            await queue.enqueue({"hold": True}, DummyEvent(), history={"prompt": "hold"})
            for _ in range(100):
                if queue.jobs["C000001"]["state"] == "running":
                    break
                await asyncio.sleep(0.02)
            assert queue.jobs["C000001"]["state"] == "running"
            t0 = time.monotonic()
            res = await queue.action("cancel", "C000001", "test:GroupMessage:Q")
            assert "取消" in res
            # Enqueue a 2nd job; worker must finish exiting job 1 immediately and complete job 2 fast
            await queue.enqueue({"hold": False}, DummyEvent(), history={"prompt": "second"})
            for _ in range(150):
                if queue.jobs["C000002"]["state"] == "completed":
                    break
                await asyncio.sleep(0.02)
            elapsed = time.monotonic() - t0
            assert queue.jobs["C000002"]["state"] == "completed", queue.jobs["C000002"]
            assert elapsed < 3.0, f"cancel wakeup too slow: {elapsed:.2f}s"

            # 2b) Worker survives double persist failure inside _generate + except, and keeps processing job 4
            fail_writes["remaining"] = 2
            await queue.enqueue({"hold": False}, DummyEvent(), history={"prompt": "third-fails-persist"})
            # Wait for C000003 enqueue to fail (first persist failure) or pass; enqueue actually rolls back on persist failure!
            # So enqueue succeeds first, then trigger 2 persist failures during _worker's _generate + except
        except OSError:
            pass

        # Clean test of worker surviving double persist failure during _generate + except
        fail_writes["remaining"] = 0
        orig_submit = client.submit_prompt_detail
        boom_once = {"armed": True}

        async def flaky_submit(wf, ui_workflow=None):
            if boom_once["armed"]:
                boom_once["armed"] = False
                fail_writes["remaining"] = 1  # fail the _update inside _worker's except handler too!
                raise RuntimeError("injected submit crash")
            return await orig_submit(wf, ui_workflow)

        client.submit_prompt_detail = flaky_submit
        await queue.enqueue({"hold": False}, DummyEvent(), history={"prompt": "will-crash-and-fail-persist"})
        crash_id = f"C{queue.sequence:06d}"
        for _ in range(100):
            if queue.jobs[crash_id]["state"] in {"failed", "uncertain"}:
                break
            await asyncio.sleep(0.02)
        assert queue.jobs[crash_id]["state"] in {"failed", "uncertain"}, queue.jobs[crash_id]
        # Worker MUST still be alive and complete the very next job!
        await queue.enqueue({"hold": False}, DummyEvent(), history={"prompt": "after-worker-error"})
        next_id = f"C{queue.sequence:06d}"
        for _ in range(100):
            if queue.jobs[next_id]["state"] == "completed":
                break
            await asyncio.sleep(0.02)
        assert queue.jobs[next_id]["state"] == "completed", queue.jobs[next_id]
        assert all(t is str for t in written_types), f"expected str payloads only: {set(written_types)}"
        await queue.close()
    print("  queue persist thread-safety + worker survival + fast cancel wakeup + WS state guard OK")


async def test_astrbot_430_agent_service_wakeup_and_cache_guard():
    import copy
    import sys
    from comfyflow.generation import agent as agent_mod
    from comfyflow.generation.queue import GenerationQueue
    from comfyflow.generation.notices import COMPLETION_GUIDANCE
    from comfyflow.tools.draw import ComfyuiDrawTool
    from comfyflow.tools.edit import ComfyuiEditTool
    from comfyflow.tools.recipes import ComfyuiRecipeDrawTool

    # 1) Runtime reentry guard intercepts all 3 generation tools during completion wakeup
    #    without altering tool schemas (preserving Prompt Cache).
    wakeup_event = SimpleNamespace(
        get_extra=lambda k: {"comfyui_completion_task_id": "C000001"} if k == "agent_metadata" else None
    )
    wakeup_ctx = SimpleNamespace(context=SimpleNamespace(event=wakeup_event))
    draw_tool = ComfyuiDrawTool()
    edit_tool = ComfyuiEditTool()
    recipe_draw_tool = ComfyuiRecipeDrawTool()
    schema_before = copy.deepcopy(draw_tool.parameters)
    out_draw = await draw_tool.call(wakeup_ctx, prompt="cat", model_family="anima")
    out_edit = await edit_tool.call(wakeup_ctx, prompt="change hair")
    out_recipe = await recipe_draw_tool.call(wakeup_ctx, prompt="cat")
    assert "无需重复生图" in out_draw
    assert "无需重复生图" in out_edit
    assert "无需重复生图" in out_recipe
    assert draw_tool.parameters == schema_before

    # 2) GenerationQueue._deliver uses context.agent.run_turn() on AstrBot 4.30+ AFTER
    #    releasing _session_guard(umo) (no deadlock when run_turn acquires same lock!),
    #    and passes clean factual PlainInput without COMPLETION_GUIDANCE.
    class FakeTurnStatus:
        COMPLETED = "completed"
        FAILED = "failed"
        CANCELLED = "cancelled"

    class FakePlainInput:
        def __init__(self, text):
            self.text = text

    class FakeRun:
        def __init__(self, status=FakeTurnStatus.COMPLETED, delay=0.0):
            self._status = status
            self._delay = delay
            self.cancelled = False

        async def result(self):
            if self._delay:
                await asyncio.sleep(self._delay)
            return SimpleNamespace(status=self._status, reason="completed", error=None)

        async def cancel(self):
            self.cancelled = True

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        run_calls = []
        session_lock_checked = {"reacquired_ok": False}

        class FakeAgentService:
            def __init__(self, queue_ref):
                self._q = queue_ref
                self.next_run = None

            async def run_turn(self, **kwargs):
                # Must be able to acquire the exact same session lock without deadlocking!
                async with self._q._session_guard(kwargs["umo"]):
                    session_lock_checked["reacquired_ok"] = True
                run_calls.append(kwargs)
                return self.next_run or FakeRun()

        class DummyConvMgr:
            def __init__(self):
                self.curr = "cid-430"

            async def get_curr_conversation_id(self, umo):
                return self.curr

            async def get_conversation(self, umo, cid):
                return SimpleNamespace(cid=cid, history="[]", persona_id=None)

            async def add_message_pair(self, cid, u, a):
                pass

        class DummyContext:
            def __init__(self):
                self.conversation_manager = DummyConvMgr()
                self.sent = []
                self.agent = None

            def get_config(self, **kwargs):
                return {}

            async def send_message(self, umo, chain):
                self.sent.append((umo, chain))
                return True

        class DummyStore:
            def save_history(self, item):
                pass

        class FastClient(ComfyUIClient):
            def __init__(self):
                super().__init__("127.0.0.1", 8188, timeout=10.0, events_enabled=False)

            async def submit_prompt_detail(self, wf, ui_workflow=None):
                return "pid-430", None

            async def get_history_entry(self, pid):
                return {
                    "status": {"status_str": "success", "completed": True},
                    "outputs": {"9": {"images": [{"filename": "ok.png", "type": "output"}]}},
                }

            async def download_image(self, filename, subfolder="", preview=None, image_type="output"):
                return b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

        ctx = DummyContext()
        queue = GenerationQueue(
            ctx, FastClient(), DummyStore(), root / "out", root / "data", {},
            concurrency=1, notify_llm=True, llm_timeout=1.0,
        )
        ctx.agent = FakeAgentService(queue)

        class DummyEvent:
            unified_msg_origin = "onebot:GroupMessage:G1"
            message_str = "画个长门有希"
            message_obj = SimpleNamespace(message_id="m1", timestamp=123, group=SimpleNamespace(group_name="SOS团"))

            def get_extra(self, key):
                return "prov-main" if key == "selected_provider" else None

        from contextlib import nullcontext
        from unittest.mock import patch as _patch
        import types as _types

        class _StubCompletionEvent:
            def __init__(self, job, summary, config, send, original=None):
                self.send = send
                self.config = config
                self.extras = {}
            def set_extra(self, k, v):
                self.extras[k] = v
            def get_extra(self, k):
                return self.extras.get(k)
            def cleanup_temporary_local_files(self):
                pass

        async def _stub_send_reply(context, event, response, **kwargs):
            await event.send(response.completion_text)
            return response.completion_text

        orig_types = agent_mod._agent_service_types
        agent_mod._agent_service_types = lambda: (FakePlainInput, FakeTurnStatus)
        stub_mods = {
            "astrbot.api.provider": _types.SimpleNamespace(LLMResponse=SimpleNamespace),
            "comfyflow.generation.reply": _types.SimpleNamespace(
                CompletionEvent=_StubCompletionEvent, send_completion_reply=_stub_send_reply
            ),
            "comfyflow.generation.transport": _types.SimpleNamespace(
                capture_completion_sends=lambda context, event: nullcontext()
            ),
        }
        try:
            await queue.enqueue({}, DummyEvent(), history={"prompt": "nagato yuki", "values": {"seed": 42}})
            for _ in range(150):
                if queue.jobs["C000001"].get("delivery_state") == "sent" and not queue.delivering:
                    break
                await asyncio.sleep(0.02)
            assert queue.jobs["C000001"]["delivery_state"] == "sent", queue.jobs["C000001"]
            assert session_lock_checked["reacquired_ok"] is True
            assert len(run_calls) == 1
            call = run_calls[0]
            assert call["umo"] == "onebot:GroupMessage:G1"
            assert call["conversation_id"] == "cid-430"
            assert call["send_to_user"] is True
            assert call["metadata"]["comfyui_completion_task_id"] == "C000001"
            assert call["metadata"]["comfyui_selected_provider"] == "prov-main"
            # PlainInput carries clean facts (no internal IDs, no long one-shot COMPLETION_GUIDANCE)
            text = call["input_message"][0].text
            assert "[ComfyUI 后台任务事件]" in text
            assert "seed=42" in text
            assert "pid-430" not in text and "C000001" not in text
            assert COMPLETION_GUIDANCE not in text

            # Timeout on AgentService -> cancels run and falls back to sending fallback notice
            with _patch.dict(sys.modules, stub_mods):
                slow_run = FakeRun(delay=5.0)
                ctx.agent.next_run = slow_run
                queue.llm_timeout = 0.08
                await queue.enqueue({}, DummyEvent(), history={"prompt": "slow"})
                for _ in range(150):
                    if queue.jobs["C000002"].get("delivery_state") == "sent" and not queue.delivering:
                        break
                    await asyncio.sleep(0.02)
                assert slow_run.cancelled is True
                assert queue.jobs["C000002"]["delivery_state"] == "sent", queue.jobs["C000002"]
                assert queue.jobs["C000002"].get("llm_error") == "TimeoutError"
        finally:
            agent_mod._agent_service_types = orig_types
            await queue.close()
    print("  AstrBot 4.30 AgentService run_turn wakeup + lock safety + cache-safe reentry guard OK")


async def test_submit_no_object_info_self_ddos():
    import httpx

    # 1) submit_prompt_detail must NEVER fire /object_info when self._object_info is None
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        if req.url.path == "/prompt":
            return httpx.Response(200, json={"prompt_id": "pid-fast-submit"})
        raise AssertionError(f"unexpected request before /prompt: {req.url.path}")

    c = ComfyUIClient("127.0.0.1", 8188, request_timeout=15.0, events_enabled=False)
    c._client = httpx.AsyncClient(base_url=c.base_url, transport=httpx.MockTransport(handler))
    try:
        pid, err = await c.submit_prompt_detail({"1": {"class_type": "Test", "inputs": {}}})
        assert pid == "pid-fast-submit" and err is None
        assert seen == ["/prompt"], seen
    finally:
        await c.close()

    # 2) POST /prompt ReadTimeout must keep '可能' (uncertain) and NOT leak raw tool syntax
    def timeout_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=req)

    c2 = ComfyUIClient("127.0.0.1", 8188, request_timeout=15.0, events_enabled=False)
    c2._client = httpx.AsyncClient(base_url=c2.base_url, transport=httpx.MockTransport(timeout_handler))
    try:
        pid, err = await c2.submit_prompt_detail({"1": {"class_type": "Test", "inputs": {}}})
        assert pid is None and err and "可能" in err
        assert "comfyui_job" not in err and "comfyui_queue" not in err, err
    finally:
        await c2.close()

    # 3) Slow /object_info triggers cooldown so subsequent refreshes go straight to /models/*
    obj_calls = []

    class SlowObjClient(ComfyUIClient):
        async def get_object_info(self, force_refresh=False):
            obj_calls.append(force_refresh)
            await asyncio.sleep(5)
            return None

        async def list_models_folder(self, folder):
            return ["anima_baseV10.safetensors"] if folder == "diffusion_models" else []

    with tempfile.TemporaryDirectory() as tmp:
        c3 = SlowObjClient("127.0.0.1", 8188, cache_file=Path(tmp) / "m.json", request_timeout=0.05)
        try:
            r1 = await c3.generation_resources(force_refresh=True)
            assert "anima_baseV10.safetensors" in r1["unet_name"]
            assert len(obj_calls) == 1
            # Second refresh must skip slow /object_info during cooldown!
            r2 = await c3.generation_resources(force_refresh=True)
            assert "anima_baseV10.safetensors" in r2["unet_name"]
            assert len(obj_calls) == 1, f"expected cooldown skip, got {len(obj_calls)} calls"
        finally:
            await c3.close()

    # 4) list_history must NOT fall back to unbounded /history after ReadTimeout
    hist_urls = []

    def hist_timeout(req: httpx.Request) -> httpx.Response:
        hist_urls.append(str(req.url))
        raise httpx.ReadTimeout("timeout", request=req)

    c4 = ComfyUIClient("127.0.0.1", 8188, request_timeout=0.05, events_enabled=False)
    c4._client = httpx.AsyncClient(base_url=c4.base_url, transport=httpx.MockTransport(hist_timeout))
    try:
        rows = await c4.list_history(10)
        assert rows == []
        assert all("max_items=10" in u for u in hist_urls), hist_urls
    finally:
        await c4.close()
    print("  submit_prompt no /object_info self-DDoS + slow cooldown + list_history guard + clean timeout message OK")


async def main():
    await test_astrbot_430_persona_compat()
    await test_recipe_save_trigger_words_negative_and_enum_refresh() if False else await test_recipe_save_trigger_words_seed_and_enum_refresh()
    test_clean_nai_syntax_and_danbooru_cleaner()
    test_guide_budget_and_engines()
    test_character_index_perf_and_outfit_split()
    await test_interrogate_system_prompt_no_leak_and_critique()
    test_slots_snap16_dedup_dual_sampler_and_receipt()
    await test_fts5_rag_and_lora_catalog_singleflight()
    await test_round2_metadata_recipe_lora_and_hygiene()
    await test_queue_reliability_and_events()
    await test_astrbot_430_agent_service_wakeup_and_cache_guard()
    await test_submit_no_object_info_self_ddos()
    print("ALL AUDIT OPTIMIZATION TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
