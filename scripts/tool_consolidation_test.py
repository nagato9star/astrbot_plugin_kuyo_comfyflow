"""验证精简后的查询、队列诊断与输出补下载。"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import httpx

import smoke_test  # noqa: F401
from comfyflow.clients.animadex import AnimaDexClient
from comfyflow.clients.comfyui import ComfyUIClient
from comfyflow.clients.external import DanbooruClient, GelbooruClient
from comfyflow.generation.queue import GenerationQueue
from comfyflow.storage.images import manage_cache, save_image
from comfyflow.storage.recipes import RecipeStore
from comfyflow.tools import ComfyuiJobTool, ComfyuiLookupTool, ComfyuiSystemStatsTool


class Client(ComfyUIClient):
    resource_family_rules = []

    def __init__(self):
        super().__init__(host="comfy", port=8188)
        self.refreshes = []
        self.selected_metadata = []
        self.model_queries = 0
        self.folder_queries = []
        self.history_queries = []
        self.downloads = []
        self.failed_files = set()
        self.queue_queries = 0
        self.stats = {"system": {"os": "Windows", "comfyui_version": "test-version", "ram_total": 32 * 1024**3},
                      "devices": [{"name": "GPU", "vram_total": 8 * 1024**3}]}
        self.resources = {
            "unet_name": ["Anima/base.safetensors", "SDXL/base.safetensors"],
            "lora_name": ["Anima/style.safetensors", "SDXL/style.safetensors"],
            "lora_meta": {"Anima/style.safetensors": {
                "categories": ["style"], "trusted_trigger_words": ["style_trigger"],
                "trigger_words": ["style_trigger"], "recommended_weight": 0.6,
            }},
            "clip_name": ["clip_1.safetensors", "clip_2.safetensors"],
            "vae_name": ["vae.safetensors"], "embeddings": ["embedding.pt"],
        }

    async def generation_resources(self, **kwargs):
        self.model_queries += 1
        return self.resources

    async def catalog_resources(self, force_refresh=False):
        return self.resources

    async def selected_lora_metadata(self, resources, names, **kwargs):
        self.selected_metadata.append((names, kwargs))
        return resources

    async def list_resources(self, *, force_refresh=False):
        self.refreshes.append(force_refresh)
        return self.resources, False

    async def list_models_folder(self, folder):
        self.folder_queries.append(folder)
        return {
            "checkpoints": ["Anima/checkpoint_only.safetensors"],
            "unet": ["Anima/unet_only.safetensors"],
            "loras": self.resources["lora_name"],
            "custom": ["nested/example.bin"],
        }.get(folder)

    async def get_history_entry(self, prompt_id):
        self.history_queries.append(prompt_id)
        return {"status": {"status_str": "success"}, "outputs": {"1": {
            "images": [{"filename": "external.png", "type": "output"}],
        }}}

    async def download_image(self, filename, subfolder="", image_type="output"):
        self.downloads.append(filename)
        return None if filename in self.failed_files else filename.encode()

    async def get_system_stats(self):
        return self.stats

    async def get_queue(self):
        self.queue_queries += 1
        return {"queue_running": [[1, "other-client-prompt"]],
                "queue_pending": [[2, "pending-backend-prompt"]]}


class Booru(DanbooruClient):
    def __init__(self, empty=False):
        self.empty, self.calls = empty, []

    async def search_artist(self, query, limit):
        self.calls.append(("artist", query, limit))
        if self.empty:
            return None
        return {"artist": "artist_name", "aliases": ["别名", "画师"],
                "posts": [{"tag_string": "watercolor sky"}, {"tag_string": "watercolor"}],
                "url": "https://example.invalid/artist"}

    async def search_character(self, query, limit):
        self.calls.append(("character", query, limit))
        if self.empty:
            return None
        return {"character": "character_name", "aliases": [],
                "posts": [{"tag_string": "blue_hair"}],
                "url": "https://example.invalid/character"}


class Gelbooru(GelbooruClient):
    def __init__(self):
        self.calls = []

    async def search_artist(self, query, limit):
        self.calls.append(("artist", query, limit))
        if not limit:
            return None
        return {"artist": "fallback_artist", "aliases": ["画师"],
                "posts": [{"tags": "watercolor"}], "url": "https://example.invalid/gelbooru"}

    async def search_character(self, query, limit):
        self.calls.append(("character", query, limit))
        return {"character": "fallback_character", "aliases": [],
                "posts": [{"tags": "blue_hair"}]}


class Animadex(AnimaDexClient):
    def __init__(self):
        super().__init__(gallery_url="")
        self.calls = []

    async def search_characters(self, query, page=1):
        self.calls.append(("character", query, page))
        return "character reference"

    async def search_artists(self, query, page=1):
        self.calls.append(("artist", query, page))
        return "artist reference"

    async def search_copyrights(self, query, page=1):
        self.calls.append(("copyright", query, page))
        return "series reference"


async def model_folder_routes():
    attempts = []
    responses = {
        "/models/diffusion_models": (200, ["Anima/base.safetensors"]),
        "/models/text_encoders": (200, ["encoder.safetensors"]),
        "/models/checkpoints": (200, ["SDXL/base.ckpt"]),
        "/models/LLM": (200, ["model.gguf"]),
        "/models/vae": (200, ["vae.safetensors"]),
    }

    def request(req):
        attempts.append(req.url.path)
        status, data = responses.get(req.url.path, (404, None))
        return httpx.Response(status, json=data)

    client = ComfyUIClient(host="comfy", port=8188)
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(request), base_url=client.base_url)
    try:
        assert await client.list_models_folder("unet") == ["Anima/base.safetensors"]
        assert await client.list_models_folder("clip") == ["encoder.safetensors"]
        assert await client.list_models_folder("checkpoints") == ["SDXL/base.ckpt"]
        assert await client.list_models_folder("LLM") == ["model.gguf"]
        assert await client.list_models_folder("VAE") == ["vae.safetensors"]
        assert await client.list_models_folder("missing") is None
        assert attempts == ["/models/diffusion_models", "/models/text_encoders", "/models/checkpoints",
                            "/models/LLM", "/models/VAE", "/models/vae", "/models/missing"]

        responses["/models/unet"] = (200, ["legacy.safetensors"])
        responses["/models/diffusion_models"] = (404, None)
        assert await client.list_models_folder("diffusion_models") == ["legacy.safetensors"]
        assert attempts[-2:] == ["/models/diffusion_models", "/models/unet"]

        for status, data, expected in [(200, [], []), (503, None, None)]:
            attempts.clear()
            responses["/models/diffusion_models"] = (status, data)
            assert await client.list_models_folder("unet") == expected
            assert attempts == ["/models/diffusion_models"]
    finally:
        await client.close()
    print("ComfyUI model folders use canonical API categories with legacy fallback on 404")


async def resources_and_sources():
    client = Client()
    tool = ComfyuiLookupTool(client=client)
    models = await tool.call(None, type="model", model_family="anima")
    assert "Anima/base" in models and "SDXL/base" not in models
    assert not client.refreshes
    await tool.call(None, type="model", refresh=True)
    assert client.refreshes[-1] is True
    prior_refreshes = client.refreshes.copy()
    loras = await tool.call(None, type="lora", model_family="anima", query="style")
    assert client.refreshes == prior_refreshes
    assert client.selected_metadata == [(["Anima/style.safetensors"], {"require_trusted": True, "allow_online": False})]
    assert "style_trigger" in loras and "SDXL/style" not in loras
    for kind, name in (("clip", "clip_1"), ("vae", "vae.safetensors"),
                       ("embedding", "embedding.pt")):
        assert name in await tool.call(None, type=kind)
    first = await tool.call(None, type="clip", limit=1)
    second = await tool.call(None, type="clip", limit=1, offset=1)
    assert "next_offset=1" in first and "clip_2" in second and "clip_1" not in second
    assert "CLIP: 2" in await tool.call(None, type="all")
    assert "CLIP: clip_1" in await tool.call(None, type="all", query="clip_1")
    refreshes_before = len(client.refreshes)
    model_queries_before = client.model_queries
    checkpoint = await tool.call(None, type="folder", folder="checkpoints", model_family="anima")
    unet = await tool.call(None, type="folder", folder="unet", model_family="anima")
    assert "checkpoint_only" in checkpoint and "unet_only" not in checkpoint
    assert "unet_only" in unet and "checkpoint_only" not in unet
    assert "nested/example.bin" in await tool.call(None, type="folder", folder="custom")
    assert "查询失败" in await tool.call(None, type="folder", folder="missing")
    assert len(client.refreshes) == refreshes_before
    assert client.model_queries == model_queries_before
    info = client.resources["lora_meta"]["Anima/style.safetensors"]
    info.update(description="适合水彩插画。" * 80, notes="详细备注", tags=["watercolor"],
                usage_tips={"strength": 0.6})
    compact = await tool.call(None, type="lora", model_family="anima", query="style")
    detailed = await tool.call(None, type="lora", model_family="anima", query="style", detail=True)
    assert "适合水彩插画" in compact and "建议权重=0.6" in compact and "style_trigger" in compact
    assert "详细备注" not in compact and "标签:" not in compact
    assert "详细备注" in detailed and "标签: watercolor" in detailed and len(detailed) > len(compact)
    for query in ({"type": "all", "query": "style"}, {"type": "folder", "folder": "loras", "model_family": "anima"}):
        short = await tool.call(None, **query)
        full = await tool.call(None, **query, detail=True)
        assert "详细备注" not in short and "详细备注" in full
        assert "style_trigger" in short and "建议权重=0.6" in short
    print("resource kinds / cross-category search / refresh / paging / compact metadata OK")

    booru, gelbooru, animadex = Booru(), Gelbooru(), Animadex()
    tool = ComfyuiLookupTool(danbooru=booru, gelbooru=gelbooru, animadex=animadex)
    artist = await tool.call(None, type="artist", query="画师")
    assert "@artist_name" in artist and "常用 tag" not in artist
    assert booru.calls[-1][2] == 0
    assert "未找到画师" in await tool.call(None, type="artist", query="不匹配的画师")
    detailed = await tool.call(None, type="artist", query="画师", detail=True, sample_limit=3)
    assert "watercolor(2)" in detailed and "参考:" in detailed and booru.calls[-1][2] == 3
    booru.empty = True
    fallback = await tool.call(None, type="character", query="角色", source="danbooru", detail=True)
    assert "来源 gelbooru" in fallback and "blue_hair(1)" in fallback
    for kind in ("copyright", "character", "artist"):
        await tool.call(None, type=kind, query="参考", source="animadex", page=2)
        assert animadex.calls[-1] == (kind, "参考", 2)
    assert "series reference" in await tool.call(None, type="copyright", query="作品")
    assert "来源 gelbooru" in await tool.call(
        None, type="artist", query="画师", source="gelbooru", detail="false"
    )
    assert gelbooru.calls[-1][2] == 20
    gallery = AnimaDexClient()
    gallery._client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"results": [
            {"slug": "artanerka", "name": "Artanerka", "trigger": "artanerka"},
            {"slug": "ask_(askzy)", "name": "Ask (Askzy)", "trigger": "ask (askzy)"},
        ]})
    ))
    try:
        tool.animadex = gallery
        result = await tool.call(None, type="artist", query="askzy")
        assert "画师词: @ask (askzy)" in result and "artanerka" not in result
        assert await gallery.gallery_artist("不存在") is None
    finally:
        await gallery.close()

    print("compact artist query / detailed tags / source fallback / AnimaDex series and paging OK")


async def recipe_discovery(root):
    store = RecipeStore(root, preferred_default="清线")
    store.save({"name": "水彩", "family": "krea2", "description": "窗边水彩插画",
                "defaults": {"model": "Krea2/base.safetensors", "loras": [], "trigger_words": ""}})
    store.save({"name": "清线", "family": "anima", "description": "干净线条与平涂",
                "defaults": {"artist": "@verified_artist", "loras": [{"name": "Anima/style.safetensors", "strength": 0.6}]}})
    before = {path.name: path.read_bytes() for path in store.recipe_dir.glob("*.json")}
    tool = ComfyuiLookupTool(store=store)
    first = await tool.call(None, type="recipe", limit=1)
    second = await tool.call(None, type="recipe", limit=1, offset=1)
    assert "next_offset=1" in first and "next_offset=" not in second
    listing = await tool.call(None, type="recipe")
    assert "水彩" in listing and "清线（默认）" in listing and "窗边水彩插画" in listing
    assert "参数：" not in listing and "comfyui_recipe_draw" in listing
    water = await tool.call(None, type="recipe", query="窗边", model_family="krea", detail=True)
    assert "水彩" in water and "清线" not in water
    assert '"loras": []' in water and '"trigger_words": ""' in water
    assert "无匹配配方" in await tool.call(None, type="recipe", query="不存在")
    assert "无匹配配方" in await tool.call(None, type="recipe", query="清线", model_family="krea2")
    assert "尚未初始化" in await ComfyuiLookupTool().call(None, type="recipe")
    assert before == {path.name: path.read_bytes() for path in store.recipe_dir.glob("*.json")}
    print("basic recipe discovery / purpose search / family aliases / paging / defaults / read-only integrity OK")


async def outputs_and_scope(root):
    client = Client()
    output = root / "output"
    shared = {}
    queue = GenerationQueue(None, client, RecipeStore(root), output, root, shared)
    shared["generation_queue"] = queue
    context = SimpleNamespace(context=SimpleNamespace(
        event=SimpleNamespace(unified_msg_origin="session-A")
    ))
    images = [{"filename": name, "type": "output"} for name in ("one.png", "two.png")]
    paths = [str(save_image(output, image["filename"], image["filename"].encode()))
             for image in images]
    job = {"id": "C000001", "state": "completed", "umo": "session-A", "prompt_id": "pid-A",
           "images": images, "paths": paths, "delivery_state": "sent"}
    queue.jobs[job["id"]] = job
    shared["last_job_ids"] = {"session-A": job["id"]}
    tool = ComfyuiJobTool(client=client, shared=shared, output_dir=output)
    old = time.time() - 10 * 86400
    for path in paths:
        os.utime(path, (old, old))
    before_bytes = [Path(path).read_bytes() for path in paths]
    result = await tool.call(context, action="fetch")
    res_env = json.loads(result)
    assert res_env["ok"] is True and res_env["data"]["paths"] == paths and not client.downloads and not client.history_queries
    assert [Path(path).read_bytes() for path in paths] == before_bytes
    assert all(Path(path).stat().st_mtime > old for path in paths)
    assert manage_cache(output, action="expired", days=7, max_mb=0)["removed"] == 0
    Path(paths[0]).unlink()
    second_timestamp = Path(paths[1]).stat().st_mtime_ns
    restored = await tool.call(context, action="fetch", task_id=job["id"])
    restored_env = json.loads(restored)
    assert restored_env["ok"] is True and paths[0] in restored_env["data"]["paths"] and client.downloads == ["one.png"]
    assert Path(paths[1]).stat().st_mtime_ns >= second_timestamp
    assert Path(paths[1]).read_bytes() == before_bytes[1]
    Path(paths[0]).unlink()
    client.failed_files.add("one.png")
    failure = await tool.call(context, action="fetch", task_id=job["id"])
    fail_env = json.loads(failure)
    assert fail_env["ok"] is False and Path(paths[1]).is_file()
    client.failed_files.clear()
    recovered = await tool.call(context, action="fetch", task_id=job["id"])
    rec_env = json.loads(recovered)
    assert rec_env["ok"] is True and rec_env["data"]["paths"] == paths and client.downloads.count("two.png") == 0
    assert job["delivery_state"] == "sent" and not queue.tasks

    await tool.call(context, action="fetch", prompt_id="external-prompt")
    previous_counts = len(client.downloads), len(client.history_queries)
    await tool.call(context, action="fetch", prompt_id="external-prompt")
    assert (len(client.downloads), len(client.history_queries)) == previous_counts
    queue.jobs["C000002"] = {**job, "id": "C000002", "umo": "session-B", "prompt_id": "pid-B"}
    tool.shared["fetched_outputs"]["pid-B"] = {"images": images, "paths": paths}
    denied = await tool.call(context, action="fetch", prompt_id="pid-B")
    denied_env = json.loads(denied)
    assert denied_env["ok"] is False and denied_env["error"]["code"] == "NOT_FOUND" and not any(path in denied for path in paths)
    denied = await tool.call(context, action="fetch", prompt_id="C000002")
    assert json.loads(denied)["ok"] is False
    assert (len(client.downloads), len(client.history_queries)) == previous_counts
    assert client.history_queries == ["external-prompt"]
    denied = await tool.call(context, action="fetch", task_id="C000002")
    assert json.loads(denied)["ok"] is False
    assert (len(client.downloads), len(client.history_queries)) == previous_counts
    for key, scope in (("C000003", "session-A"), ("C000004", "session-B")):
        queue.jobs[key] = {"id": key, "umo": scope, "state": "running", "prompt_id": key}
    active = await tool.call(context, action="fetch", task_id="C000003")
    active_env = json.loads(active)
    assert active_env["ok"] is False and "后台处理" in active_env["error"]["message"] and len(client.downloads) == previous_counts[0]
    local = await tool.call(context, action="queue", include_ids=True)
    local_env = json.loads(local)
    session_jobs = local_env["item"]["session_queue"]["jobs"]
    assert len(session_jobs) == 1 and session_jobs[0]["task_id"] == "C000003", local_env
    assert "C000004" not in local and "other-client-prompt" not in local
    assert (local_env.get("internal") or {}).get("do_not_echo") is True
    assert queue.find("C000003", "session-A") is not None
    assert queue.find("C000004", "session-A") is None
    queue.jobs["C000005"] = {**queue.jobs["C000003"], "id": "C000005"}
    two_jobs_env = json.loads(await tool.call(context, action="queue"))
    assert len(two_jobs_env["item"]["session_queue"]["jobs"]) == 2
    status = await tool.call(context, action="status", task_id="C000001")
    status_env = json.loads(status)
    assert status_env["ok"] is True and status_env["item"]["images_count"] == 2 and not any(path in status for path in paths)

    stats = ComfyuiSystemStatsTool(client=client)
    global_queue = await stats.call(context)
    assert "other-client-prompt" not in global_queue and "GPU" in global_queue
    assert "运行中 1 个，待执行 1 个" in global_queue
    assert "pending-backend-prompt" not in global_queue
    assert "ComfyUI 版本: test-version" in global_queue
    count = client.queue_queries
    system_only = await stats.call(context, include_queue=False)
    assert "other-client-prompt" not in system_only and client.queue_queries == count
    client.stats = None
    assert "运行中 1 个，待执行 1 个" in await stats.call(context)
    direct = ComfyuiJobTool(client=client)
    result = await direct.call(context, action="status", prompt_id="external-prompt", include_ids=True)
    direct_env = json.loads(result)
    assert direct_env["ok"] is True and direct_env["item"]["prompt_id"] == "external-prompt"
    assert "other-client-prompt" not in await direct.call(context, action="queue", include_ids=True)
    print("output reuse / selective recovery / partial failure retry / external prompt recovery OK")
    print("session task isolation / active download guard / global GPU and queue diagnostics OK")


async def untruncated_lora_metadata():
    long_notes = (
        "Acceleration LoRA note prefix. " + ("detail_segment " * 40) + "TAIL_MARKER_MODEL_SAMPLING_SHIFT_5"
    )
    long_desc = (
        "<p>Rich HTML Civitai description. </p>" + ("sentence_block " * 55) + "END_OF_DESC_MARKER"
    )
    many_triggers = [f"trig_{i:02d}" for i in range(20)]
    norm = ComfyUIClient.normalize_lora_metadata({
        "notes": long_notes,
        "modelDescription": long_desc,
        "civitai": {"trainedWords": many_triggers},
        "usage_tips": "use strength 1.0 with euler/simple and custom tail tips " + ("tip " * 60) + "END_TIP",
    })
    assert "TAIL_MARKER_MODEL_SAMPLING_SHIFT_5" in norm["notes"]
    assert "END_OF_DESC_MARKER" in norm["description"]
    assert "END_TIP" in norm["usage_tips"]
    assert len(norm["trigger_words"]) == 20 and norm["trigger_words"][-1] == "trig_19"

    # Relative path model_info resolves catalog entry + server file_path metadata without 240-char truncation.
    def handler(req):
        if req.url.path == "/api/lm/loras/list":
            return httpx.Response(200, json={
                "items": [{
                    "file_name": "turbo.safetensors",
                    "file_path": "G:/ComfyUI/models/loras/Moss/turbo.safetensors",
                    "notes": long_notes,
                    "usage_tips": '{"strength": 1.0}',
                    "tags": ["tool", "moss"],
                    "civitai": {"trainedWords": many_triggers},
                }],
                "total_pages": 1,
            })
        if req.url.path == "/api/lm/loras/metadata":
            if req.url.params.get("file_path") == "G:/ComfyUI/models/loras/Moss/turbo.safetensors":
                return httpx.Response(200, json={"metadata": {"description": long_desc}})
            return httpx.Response(404)
        return httpx.Response(404)

    class MetaClient(ComfyUIClient):
        resource_family_rules = []

        async def generation_resources(self, **kwargs):
            return {
                "unet_name": [],
                "lora_name": ["Moss/turbo.safetensors"],
                "lora_meta": {"Moss/turbo.safetensors": norm},
            }

        async def catalog_resources(self, force_refresh=False):
            return await self.generation_resources()

        async def selected_lora_metadata(self, resources, names, **kwargs):
            return resources

    client = MetaClient(host="comfy", port=8188)
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=client.base_url)
    try:
        lm_meta = await client.get_lora_manager_metadata("Moss/turbo.safetensors")
        assert lm_meta and "TAIL_MARKER_MODEL_SAMPLING_SHIFT_5" in lm_meta["notes"]
        assert "END_OF_DESC_MARKER" in lm_meta["description"]

        tool = ComfyuiLookupTool(client=client)
        detailed_page = await tool.call(None, type="lora", model_family="moss", detail=True)
        assert "TAIL_MARKER_MODEL_SAMPLING_SHIFT_5" in detailed_page
        assert "END_OF_DESC_MARKER" in detailed_page
        assert "trig_19" in detailed_page

        compact_page = await tool.call(None, type="lora", model_family="moss", detail=False)
        assert "TAIL_MARKER_MODEL_SAMPLING_SHIFT_5" not in compact_page
        assert "END_OF_DESC_MARKER" not in compact_page

        model_info = await tool.call(None, type="model_info", query="Moss/turbo.safetensors")
        assert "TAIL_MARKER_MODEL_SAMPLING_SHIFT_5" in model_info
        assert "END_OF_DESC_MARKER" in model_info
        assert "trig_19" in model_info
    finally:
        await client.close()
    print("untruncated LoRA metadata / detail paging / catalog file_path resolution OK")


async def main():
    await model_folder_routes()
    await resources_and_sources()
    await untruncated_lora_metadata()
    with tempfile.TemporaryDirectory() as directory:
        await recipe_discovery(Path(directory) / "recipes")
        await outputs_and_scope(Path(directory))
    print("tool consolidation regressions OK")


if __name__ == "__main__":
    asyncio.run(main())
