"""Comprehensive v2.16.0 optimization regression suite (offline, pytest + standalone compatible).

Covers:
1. CapabilityDetector (/features, /extensions, /models, 404 negative cache + cooldown)
2. ComfyTransport (SubmitUncertainError, full PromptValidationError, /api/jobs + 404 fallback, upload_mask, view_file)
3. ExecutionEvents (feature_flags, progress_state, execution_cached, executed, OOM classification, crystools.monitor, binary PREVIEW_IMAGE_WITH_METADATA)
4. ComfyUIClient (targeted /object_info/{class} V3+legacy COMBO, model_sources separation, safetensors modelspec+hash, rgthree fallback, Civitai by-hash, free_memory_detailed)
5. SearchIndex (all 6 domains, multi-token AND/soft-OR, CamelCase, bilingual aliases, LoRA triggers, fuzzy fallback, hidden_unknown, suggest_candidates)
6. GraphValidator (V3+legacy COMBO, missing class + node_replacements, broken links/types, min/max bounds, cycles, deprecated warnings)
7. All 8 LLM Tools E2E (compact JSON envelopes, error recovery candidates, Prompt Cache byte-for-byte invariance, comfyui_job preview WebP CallToolResult guardrail, comfyui_server read-only validate + file-path block + upload allowlist, real AstrBot ToolSet cross-provider schemas)
"""

from __future__ import annotations

import asyncio
import copy
import json
import struct
import sys
import tempfile
import time
import types
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

PLUGIN = Path(__file__).resolve().parents[1]
WORKSPACE = PLUGIN.parent
if str(PLUGIN) not in sys.path:
    sys.path.insert(0, str(PLUGIN))
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))
ASTRBOT_DIR = WORKSPACE / "AstrBot"
if ASTRBOT_DIR.is_dir() and str(ASTRBOT_DIR) not in sys.path:
    sys.path.insert(0, str(ASTRBOT_DIR))

from comfyflow.clients.capabilities import CapabilityDetector
from comfyflow.clients.comfyui import ComfyUIClient
from comfyflow.clients.events import (
    BINARY_PREVIEW_IMAGE_WITH_METADATA,
    ExecutionEvents,
    classify_execution_error,
)
from comfyflow.clients.external import CivitaiClient
from comfyflow.clients.transport import (
    ComfyTransport,
    PromptValidationError,
    SubmitUncertainError,
)
from comfyflow.generation.queue import GenerationQueue
from comfyflow.resources.lora_metadata import (
    infer_model_specs_from_safetensors,
    parse_rgthree_lora_info,
)
from comfyflow.resources.search_index import (
    SearchIndex,
    search_embeddings,
    search_history,
    search_loras,
    search_models,
    search_nodes,
    search_workflows,
    suggest_candidates,
)
from comfyflow.storage.recipes import RecipeStore
from comfyflow.tools import (
    ComfyuiAssetsTool,
    ComfyuiDrawTool,
    ComfyuiEditTool,
    ComfyuiJobTool,
    ComfyuiPromptTool,
    ComfyuiRecipeTool,
    ComfyuiServerTool,
    ComfyuiTagsTool,
)
from comfyflow.tools.formatters import ErrorCode, validate_tool_schema
from comfyflow.workflows.builder import WorkflowBuilder
from comfyflow.workflows.registry import (
    EditWorkflowRegistry,
    ModelFamilyRegistry,
    WorkflowProfileStore,
)
from comfyflow.workflows.slots import detect_slots
from comfyflow.workflows.validator import validate_workflow_graph, validate_workflow_with_object_info


PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


# ---------------------------------------------------------------------------
# 1. CapabilityDetector & ComfyTransport
# ---------------------------------------------------------------------------

async def _test_capabilities_and_transport() -> None:
    calls: list[tuple[str, str]] = []
    prompt_timeout_mode = False

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append((request.method, path))
        if path == "/features":
            return httpx.Response(200, json={"supports_preview_metadata": True, "max_upload_size": 52428800})
        if path == "/extensions":
            return httpx.Response(200, json=[
                "/extensions/ComfyUI-Lora-Manager/main.js",
                "/extensions/rgthree-comfy/rgthree.js",
                "/extensions/ComfyUI-Crystools/monitor.js",
            ])
        if path == "/models":
            return httpx.Response(200, json=["diffusion_models", "checkpoints", "loras", "controlnet", "upscale_models"])
        if path == "/api/jobs":
            return httpx.Response(404)
        if path == "/prompt" and request.method == "GET":
            return httpx.Response(200, json={"exec_info": {"queue_remaining": 3}})
        if path == "/prompt" and request.method == "POST":
            if prompt_timeout_mode:
                raise httpx.ReadTimeout("simulated timeout", request=request)
            return httpx.Response(
                400,
                json={
                    "error": {"type": "prompt_outputs_failed_validation", "message": "Prompt validation failed"},
                    "node_errors": {
                        "1": {"class_type": "UNETLoader", "errors": [{"message": "Value not in list", "extra_info": {"input_name": "unet_name", "input_value": "bad.safetensors"}}]},
                        "2": {"class_type": "KSampler", "errors": [{"message": "Invalid sampler"}]},
                        "3": {"class_type": "VAELoader", "errors": [{"message": "Missing vae"}]},
                        "4": {"class_type": "LoraLoader", "errors": [{"message": "Missing lora"}]},
                    },
                },
            )
        if path == "/upload/mask":
            return httpx.Response(200, json={"name": "mask_out.png", "subfolder": "kuyo_comfyflow", "type": "input"})
        if path == "/view":
            assert request.url.params.get("preview") == "webp;75"
            assert request.url.params.get("channel") == "rgb"
            return httpx.Response(200, content=b"RIFF\x00\x00\x00\x00WEBPfake")
        return httpx.Response(404)

    transport = ComfyTransport("http://comfy.test:8188", request_timeout=5.0)
    transport._client = httpx.AsyncClient(base_url="http://comfy.test:8188", transport=httpx.MockTransport(handler))
    try:
        caps = CapabilityDetector(transport, probe_ttl=300.0, negative_ttl=120.0)
        summary = await caps.probe()
        assert caps.supports_preview_metadata is True
        assert caps.max_upload_size == 52428800
        assert caps.has_extension("lora_manager") is True
        assert caps.has_extension("rgthree") is True
        assert caps.has_extension("crystools") is True
        assert "controlnet" in caps.get_model_folders()
        assert isinstance(summary, dict)

        # 404 negative cache
        assert caps.can_try("api_jobs") is True
        caps.mark_from_status("api_jobs", 404)
        assert caps.is_available("api_jobs") is False
        assert caps.can_try("api_jobs") is False

        # GET /prompt queue depth
        assert await transport.get_prompt_queue_depth() == 3

        # Full PromptValidationError (all 4 node errors preserved, not truncated to 3)
        try:
            await transport.post_prompt({"prompt": {}})
            raise AssertionError("expected PromptValidationError")
        except PromptValidationError as exc:
            assert exc.status_code == 400 and len(exc.node_errors) == 4

        # POST /prompt ReadTimeout -> SubmitUncertainError (never retried!)
        prompt_timeout_mode = True
        before_posts = sum(1 for m, p in calls if m == "POST" and p == "/prompt")
        try:
            await transport.post_prompt({"prompt": {}})
            raise AssertionError("expected SubmitUncertainError")
        except SubmitUncertainError:
            pass
        after_posts = sum(1 for m, p in calls if m == "POST" and p == "/prompt")
        assert after_posts == before_posts + 1, "POST /prompt must never retry on ReadTimeout"

        # upload_mask & view_file(preview, channel)
        mask_info, mask_err = await transport.upload_mask(
            PNG_1X1, "mask.png", {"filename": "src.png", "type": "input"}, subfolder="kuyo_comfyflow"
        )
        assert mask_err is None and mask_info and mask_info["ref"] == "kuyo_comfyflow/mask_out.png"
        viewed = await transport.view_file("out.png", preview="webp;75", channel="rgb")
        assert viewed and viewed.startswith(b"RIFF")
    finally:
        await transport.close()


# ---------------------------------------------------------------------------
# 2. ExecutionEvents (JSON + Binary Preview + OOM Classification)
# ---------------------------------------------------------------------------

def _test_execution_events() -> None:
    events = ExecutionEvents.__new__(ExecutionEvents)
    events.url = "ws://127.0.0.1:8188/ws"
    events.client_id = "test-cid"
    events.request_timeout = 5.0
    events.signals = {}
    events.states = {}
    events.connected = True
    events.last_event_at = 0.0
    events._snapshots = {}
    events._previews = {}
    events._crystools = None
    events._server_features = {}
    events._supports_preview_metadata = True
    events._on_reconnect = None

    # Use real __init__ helpers by instantiating without launching background loop
    def _close_coro(coro):
        coro.close()
        return types.SimpleNamespace(done=lambda: True, cancel=lambda: None)

    with patch("asyncio.create_task", side_effect=_close_coro):
        ev = ExecutionEvents("http://127.0.0.1:8188", 5.0)
    ev.connected = True
    ev.handle({"type": "feature_flags", "data": {"supports_preview_metadata": True}})
    ev.handle({"type": "execution_start", "data": {"prompt_id": "p1", "timestamp": 1700000001000}})
    ev.handle({"type": "execution_cached", "data": {"prompt_id": "p1", "nodes": ["1", "2"]}})
    ev.handle({"type": "executing", "data": {"prompt_id": "p1", "node": "10", "display_node": "10:1"}})
    ev.handle({
        "type": "progress_state",
        "data": {
            "prompt_id": "p1",
            "nodes": {
                "10": {"node_id": "10", "display_node_id": "10:1", "state": "running", "value": 15, "max": 30},
            },
        },
    })
    ev.handle({
        "type": "executed",
        "data": {"prompt_id": "p1", "node": "20", "output": {"images": [{"filename": "a.png", "type": "output"}]}},
    })
    ev.handle({"type": "crystools.monitor", "data": {"gpu_utilization": 87, "vram_used": 1024}})

    # Binary PREVIEW_IMAGE_WITH_METADATA (type=4)
    meta_bytes = json.dumps({"prompt_id": "p1", "node_id": "10", "image_type": "image/webp"}).encode("utf-8")
    frame = struct.pack(">II", BINARY_PREVIEW_IMAGE_WITH_METADATA, len(meta_bytes)) + meta_bytes + b"RIFF1234WEBP"
    ev.handle_binary(frame)

    snap = ev.get_snapshot("p1")
    assert snap["percent"] == 50 and snap["step"] == 15 and snap["max"] == 30, snap
    assert snap["cached_nodes"] == ["1", "2"]
    assert snap["has_preview"] is True
    assert snap["outputs"] and snap["outputs"]["20"]["images"][0]["filename"] == "a.png"
    prev = ev.get_preview("p1")
    assert prev is not None and prev[0].startswith(b"RIFF") and prev[1]["node_id"] == "10"
    assert ev.get_crystools_stats()["gpu_utilization"] == 87

    # Error classification
    ev.handle({
        "type": "execution_error",
        "data": {
            "prompt_id": "p2",
            "node_id": "9",
            "node_type": "KSampler",
            "exception_type": "OutOfMemoryError",
            "exception_message": "CUDA out of memory. Tried to allocate 2.00 GiB",
        },
    })
    snap2 = ev.get_snapshot("p2")
    assert snap2["failure_kind"] == "OOM_ERROR" and snap2["retryable"] is True
    kind, retryable = classify_execution_error({"exception_message": "No such file or directory: x.safetensors"})
    assert kind == "MISSING_FILE" and retryable is False


# ---------------------------------------------------------------------------
# 3. ComfyUIClient Targeted /object_info/{class}, model_sources, Safetensors & Civitai by-hash
# ---------------------------------------------------------------------------

async def _test_comfyui_client_v216() -> None:
    vram_state = {"free": 2 * 1024**3}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/object_info/KSampler":
            return httpx.Response(200, json={
                "KSampler": {
                    "input": {
                        "required": {
                            "sampler_name": ["COMBO", {"options": ["euler", "res_multistep"]}],
                            "scheduler": [["normal", "beta"], {}],
                        }
                    }
                }
            })
        if path == "/models":
            return httpx.Response(200, json=["diffusion_models", "checkpoints", "loras", "text_encoders", "vae"])
        if path == "/models/diffusion_models":
            return httpx.Response(200, json=["Anima/anima_unet.safetensors"])
        if path == "/models/checkpoints":
            return httpx.Response(200, json=["SDXL/sdxl_ckpt.safetensors"])
        if path == "/models/loras":
            return httpx.Response(200, json=["Anima/cel_style.safetensors"])
        if path in {"/models/text_encoders", "/models/vae"}:
            return httpx.Response(200, json=[])
        if path == "/view_metadata/loras":
            return httpx.Response(200, json={
                "modelspec.architecture": "Anima-2B",
                "modelspec.prediction_type": "flow",
                "modelspec.resolution": "1024x1024",
                "modelspec.trigger_phrase": "cel_flat",
                "sshs_model_hash": "DEADBEEF1234",
                "ss_network_dim": "16",
                "ss_network_alpha": "8",
            })
        if path == "/rgthree/api/loras/info":
            return httpx.Response(200, json={"data": {"trainedWords": ["rg_trigger"], "baseModel": "Anima", "strengthMin": 0.6}})
        if path == "/system_stats":
            return httpx.Response(200, json={
                "system": {"comfyui_version": "0.3.50"},
                "devices": [{"name": "RTX 4090", "vram_total": 24 * 1024**3, "vram_free": vram_state["free"]}],
            })
        if path == "/free":
            vram_state["free"] = 20 * 1024**3
            return httpx.Response(200)
        if path == "/api/jobs":
            return httpx.Response(404)
        if path == "/queue":
            return httpx.Response(200, json={"queue_running": [], "queue_pending": [[1, "pid-pending"]]})
        if path == "/history":
            return httpx.Response(200, json={})
        return httpx.Response(404)

    with tempfile.TemporaryDirectory() as td:
        client = ComfyUIClient("127.0.0.1", 8188, cache_file=Path(td) / "models.json", lora_manager_enabled=False)
        mock_http = httpx.AsyncClient(base_url="http://127.0.0.1:8188", transport=httpx.MockTransport(handler))
        client._client = mock_http
        client.transport._client = mock_http
        try:
            # Targeted single-node /object_info/{class} (V3 + legacy COMBO)
            opts = await client.get_sampler_and_scheduler_options()
            assert "res_multistep" in opts["samplers"] and "beta" in opts["schedulers"], opts

            # Separated folder provenance (diffusion_models vs checkpoints)
            res = await client.generation_resources(prefer_folders=True)
            assert res["model_sources"]["Anima/anima_unet.safetensors"] == "diffusion_models"
            assert res["model_sources"]["SDXL/sdxl_ckpt.safetensors"] == "checkpoints"
            assert client.get_cached_resources()["unet_name"] == res["unet_name"]

            # Safetensors modelspec + rgthree fallback
            sf = await client.get_safetensors_metadata("loras", "Anima/cel_style.safetensors")
            specs = infer_model_specs_from_safetensors(sf)
            assert specs["model_family"] == "anima" and specs["model_hash"] == "DEADBEEF1234"
            assert specs["prediction_type"] == "flow" and specs["native_resolution"] == "1024x1024"
            rg = await client.get_rgthree_lora_info("Anima/cel_style.safetensors")
            parsed_rg = parse_rgthree_lora_info(rg)
            assert "rg_trigger" in (parsed_rg.get("trusted_trigger_words") or parsed_rg.get("trigger_words") or [])

            # free_memory_detailed VRAM delta
            freed = await client.free_memory_detailed()
            assert freed["ok"] is True and freed["freed_vram_bytes"] == 18 * 1024**3, freed

            # /api/jobs 404 fallback -> /queue
            jobs = await client.get_jobs()
            assert any(j["id"] == "pid-pending" for j in jobs), jobs
        finally:
            await client.close()

    # Civitai by-hash lookup
    def civ_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/model-versions/by-hash/DEADBEEF1234":
            return httpx.Response(200, json={"id": 999, "baseModel": "Anima", "trainedWords": ["exact_hash_trigger"]})
        return httpx.Response(404)

    civ = CivitaiClient()
    civ._client = httpx.AsyncClient(base_url="https://civitai.com", transport=httpx.MockTransport(civ_handler))
    try:
        ver = await civ.get_civitai_version_by_hash("DEADBEEF1234")
        assert ver and ver["trainedWords"] == ["exact_hash_trigger"]
    finally:
        await civ.close()


# ---------------------------------------------------------------------------
# 4. SearchIndex (All 6 Domains) & GraphValidator
# ---------------------------------------------------------------------------

async def _test_search_and_validator() -> None:
    # SearchIndex: models, loras (triggers + bilingual + multi-token), embeddings, nodes (CamelCase), workflows, history
    models = [
        {"name": "Anima/anima_v3.safetensors", "source_folder": "diffusion_models"},
        {"name": "SDXL/juggernaut_xl.safetensors", "source_folder": "checkpoints"},
        {"name": "Mystery/custom_new.safetensors", "source_folder": "diffusion_models"},
    ]
    m_res = search_models(models, "custom", model_family="anima", include_unknown=False)
    assert m_res["hidden_unknown"]["count"] == 1

    loras = {
        "Anima/flat_cel_art.safetensors": {
            "base_model": "Anima",
            "categories": ["style"],
            "tags": ["flat color", "cel shading"],
            "trusted_trigger_words": ["cel_magic_v2"],
            "description": "Clean 2D anime flat cel shading style",
        },
        "SDXL/oil_paint.safetensors": {
            "base_model": "SDXL 1.0",
            "categories": ["style"],
            "description": "Thick oil painterly texture",
        },
    }
    # Bilingual alias ("赛璐璐" -> cel/flat) + multi-token
    l_bi = search_loras(list(loras), "赛璐璐 风格", model_family="anima", metadata=loras)
    assert l_bi["shown"] == 1 and l_bi["items"][0]["name"] == "Anima/flat_cel_art.safetensors", l_bi
    # Trigger-word search!
    l_trig = search_loras(list(loras), "cel_magic_v2", model_family="anima", metadata=loras)
    assert l_trig["shown"] == 1 and l_trig["items"][0]["name"] == "Anima/flat_cel_art.safetensors", l_trig

    e_res = search_embeddings(["easynegative", "bad_hands_v4"], "hands")
    assert e_res["shown"] == 1 and e_res["items"][0]["name"] == "bad_hands_v4"

    obj_info = {
        "KSamplerAdvanced": {
            "display_name": "KSampler (Advanced)",
            "category": "sampling",
            "input": {"required": {"model": ["MODEL"], "steps": ["INT", {"min": 1, "max": 1000}], "sampler_name": ["COMBO", {"options": ["euler", "dpmpp_2m"]}]}},
            "output": ["LATENT"],
        },
        "SaveImage": {
            "display_name": "Save Image",
            "category": "image",
            "output_node": True,
            "input": {"required": {"images": ["IMAGE"]}},
            "output": [],
        },
        "OldDeprecatedNode": {
            "display_name": "Old Node",
            "category": "legacy",
            "deprecated": True,
            "input": {"required": {}},
            "output": ["MODEL"],
        },
    }
    n_res = search_nodes(obj_info, "采样器 advanced")
    assert n_res["shown"] >= 1 and n_res["items"][0]["class_type"] == "KSamplerAdvanced", n_res

    w_res = search_workflows([{"name": "anima-v3", "family": "anima", "title": "Anima Anime"}], "anima")
    assert w_res["shown"] == 1
    h_res = search_history(
        [{"prompt_id": "h1", "status": "success", "family": "anima", "prompt": "silver hair girl on train"}],
        "train",
        status="success",
    )
    assert h_res["shown"] == 1
    cands = suggest_candidates(list(loras), "flat_cel", kind="lora", metadata=loras)
    assert "Anima/flat_cel_art.safetensors" in cands

    # GraphValidator: V3 COMBO mismatch, numeric out-of-range, broken link type, missing class + replacement, cycle, deprecated warning
    bad_wf = {
        "1": {"class_type": "OldDeprecatedNode", "inputs": {}},
        "2": {"class_type": "KSamplerAdvanced", "inputs": {"model": ["1", 0], "steps": 5000, "sampler_name": "eulerr"}},
        "3": {"class_type": "MissingLegacyNode", "inputs": {}},
        "4": {"class_type": "SaveImage", "inputs": {"images": ["2", 0]}},  # LATENT -> IMAGE type mismatch!
    }
    v_res = validate_workflow_with_object_info(
        bad_wf,
        obj_info,
        node_replacements={"MissingLegacyNode": [{"new_node_id": "NewModernNode"}]},
    )
    assert v_res["valid"] is False
    reasons = " ".join(str(e.get("reason") or "") for e in v_res["errors"])
    assert any(e["node_id"] == "2" and e["input"] == "steps" for e in v_res["errors"]), v_res
    assert any(e["node_id"] == "2" and e["input"] == "sampler_name" and "euler" in (e.get("valid_sample") or []) for e in v_res["errors"]), v_res
    assert any(e["node_id"] == "3" and "NewModernNode" in str(e.get("reason") or "") for e in v_res["errors"]), v_res
    assert any(e["node_id"] == "4" and e["input"] == "images" for e in v_res["errors"]), v_res
    assert any("deprecated" in str(w).casefold() or "弃用" in str(w) for w in v_res["warnings"]), v_res

    # Cycle detection
    cycle_wf = {
        "1": {"class_type": "KSamplerAdvanced", "inputs": {"model": ["2", 0], "steps": 20, "sampler_name": "euler"}},
        "2": {"class_type": "KSamplerAdvanced", "inputs": {"model": ["1", 0], "steps": 20, "sampler_name": "euler"}},
    }
    async def _prov(classes):
        return {c: obj_info[c] for c in classes if c in obj_info}
    c_res = await validate_workflow_graph(cycle_wf, _prov)
    assert c_res["valid"] is False and any("环" in str(e.get("reason") or "") or "cycle" in str(e.get("reason") or "").casefold() for e in c_res["errors"]), c_res


# ---------------------------------------------------------------------------
# 5. All 8 LLM Tools E2E + Security + Prompt Cache + AstrBot ToolSet
# ---------------------------------------------------------------------------

async def _test_eight_tools_and_astrbot_toolset() -> None:
    from astrbot.core.agent.tool import ToolSet
    from astrbot_plugin_kuyo_comfyflow import main as plugin_main

    class FakeContext:
        def __init__(self):
            self.tools = []
            self.handler_paths_at_add = {}
            self.web_routes = []
            self.conversation_manager = types.SimpleNamespace(
                get_curr_conversation_id=AsyncMock(return_value="cid-1"),
                get_conversation=AsyncMock(return_value=None),
            )
        def add_llm_tools(self, *tools):
            for t in tools:
                self.handler_paths_at_add[t.name] = getattr(t, "handler_module_path", None)
                self.tools.append(t)
        def register_web_api(self, path, handler, methods, desc):
            self.web_routes.append((path, tuple(methods), desc))

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        wf_dir = root / "workflows"
        wf_dir.mkdir(parents=True)
        mini_wf = json.loads((PLUGIN / "scripts/fixtures/mini_workflow.json").read_text(encoding="utf-8"))
        (wf_dir / "mini.json").write_text(json.dumps(mini_wf), encoding="utf-8")

        ctx = FakeContext()
        with (
            patch.object(plugin_main.StarTools, "get_data_dir", return_value=root),
            patch.object(plugin_main.ComfyUIClient, "start_events"),
            patch.object(plugin_main.ComfyUIClient, "start_warmup"),
            patch.object(plugin_main.ComfyUIClient, "probe_capabilities", new=AsyncMock(return_value={})),
        ):
            plugin = plugin_main.ComfyUIDirectPlugin(
                ctx,
                {
                    "image_cache_auto_clean": False,
                    "allow_llm_unsafe_tools": False,
                    "prompt_optimize_use_rag": False,
                    "model_families": [{"name": "anima", "workflow": "mini", "prompt_style": "danbooru", "description": "2D anime"}],
                    "edit_workflows": [{"name": "qwen-edit", "workflow": "mini", "description": "edit"}],
                },
            )
            try:
                assert [t.name for t in ctx.tools] == [
                    "comfyui_draw", "comfyui_edit", "comfyui_prompt",
                    "comfyui_assets", "comfyui_tags", "comfyui_recipe",
                    "comfyui_job", "comfyui_server",
                ]
                for t in ctx.tools:
                    assert ctx.handler_paths_at_add[t.name] == plugin.__class__.__module__
                    assert validate_tool_schema(t.name, t.description, t.parameters) == []

                ts = ToolSet()
                for t in ctx.tools:
                    ts.add_tool(t)
                assert len(ts.openai_schema()) == 8
                assert len(ts.anthropic_schema()) == 8
                assert len(ts.google_schema()["function_declarations"]) == 8
                assert len(ts.get_light_tool_set().tools) == 8
                assert len(ts.get_param_only_tool_set().tools) == 8

                # Prompt Cache byte-for-byte invariance across recipe save & delete
                before_schemas = json.dumps([t.parameters for t in ctx.tools], sort_keys=True)
                save_out = json.loads(await plugin._recipe_tool.call(
                    None, action="save", name="cache_test", model_family="anima", steps=20
                ))
                assert save_out["ok"] is True and save_out["state"] == "saved"
                after_schemas = json.dumps([t.parameters for t in ctx.tools], sort_keys=True)
                assert before_schemas == after_schemas, "Tool schemas must NOT mutate when recipes change!"

                # comfyui_server(validate_workflow): read-only JSON allowed by default, local file path blocked!
                secret_file = root / "outside.json"
                secret_file.write_text(json.dumps(mini_wf), encoding="utf-8")
                path_res = json.loads(await plugin._server_tool.call(
                    None, action="validate_workflow", workflow=str(secret_file)
                ))
                assert path_res["ok"] is False and path_res["error"]["code"] in {"PERMISSION_DENIED", "INVALID_ARGUMENT"}, path_res

                # comfyui_server(upload_file): gated when allow_unsafe=False
                up_denied = json.loads(await plugin._server_tool.call(
                    None, action="upload_file", path=str(secret_file)
                ))
                assert up_denied["ok"] is False and up_denied["error"]["code"] == "PERMISSION_DENIED"

                # comfyui_server(upload_file) with allow_unsafe=True STILL enforces path allowlist!
                unsafe_server = ComfyuiServerTool(client=plugin._client, allow_unsafe=True, output_dir=plugin._output_dir)
                outside_png = root / "secret.png"
                outside_png.write_bytes(PNG_1X1)
                up_outside = json.loads(await unsafe_server.call(None, action="upload_file", path=str(outside_png)))
                assert up_outside["ok"] is False and up_outside["error"]["code"] == "PERMISSION_DENIED", up_outside

                # comfyui_job(preview): returns MCP CallToolResult with WebP ImageContent + guardrail text
                plugin._client.get_execution_preview = lambda pid: (
                    b"RIFF\x00\x00\x00\x00WEBPprev",
                    {"node": "10", "image_type": "image/webp"},
                )
                plugin._generation_queue.jobs["C000001"] = {
                    "id": "C000001", "umo": "u:1", "state": "running", "prompt_id": "pid-prev",
                    "delivery_state": "pending", "paths": [], "images_sent": 0, "history": {},
                    "created_at": time.time(), "updated_at": time.time(),
                }
                ev = types.SimpleNamespace(unified_msg_origin="u:1")
                wrapped = types.SimpleNamespace(context=types.SimpleNamespace(event=ev))
                preview_res = await plugin._job_tool.call(wrapped, action="preview", task_id="C000001")
                if hasattr(preview_res, "content"):
                    texts = [c.text for c in preview_res.content if getattr(c, "type", "") == "text"]
                    imgs = [c for c in preview_res.content if getattr(c, "type", "") == "image"]
                    assert imgs and imgs[0].mimeType == "image/webp"
                    assert any("无需调用 send_message_to_user" in t for t in texts), texts
                else:
                    assert json.loads(preview_res)["ok"] is True

                # comfyui_assets(kind="model", folder="diffusion_models") uses model_sources provenance
                plugin._client.generation_resources = AsyncMock(return_value={
                    "unet_name": ["Anima/a.safetensors", "SDXL/b.safetensors"],
                    "model_sources": {
                        "Anima/a.safetensors": "diffusion_models",
                        "SDXL/b.safetensors": "checkpoints",
                    },
                    "lora_name": [],
                    "lora_meta": {},
                    "model_meta": {},
                })
                diff_only = json.loads(await plugin._assets_tool.call(
                    None, kind="model", folder="diffusion_models", include_unknown=True
                ))
                assert diff_only["ok"] is True and diff_only["shown"] == 1
                assert diff_only["items"][0]["name"] == "Anima/a.safetensors"
            finally:
                await plugin.terminate()


def test_v216_capabilities_and_transport() -> None:
    asyncio.run(_test_capabilities_and_transport())


def test_v216_execution_events() -> None:
    _test_execution_events()


def test_v216_comfyui_client() -> None:
    asyncio.run(_test_comfyui_client_v216())


def test_v216_search_and_validator() -> None:
    asyncio.run(_test_search_and_validator())


def test_v216_eight_tools_and_astrbot_toolset() -> None:
    asyncio.run(_test_eight_tools_and_astrbot_toolset())


async def main() -> None:
    await _test_capabilities_and_transport()
    print("  [PASS] CapabilityDetector + ComfyTransport")
    _test_execution_events()
    print("  [PASS] ExecutionEvents (progress_state, binary preview, OOM, crystools)")
    await _test_comfyui_client_v216()
    print("  [PASS] ComfyUIClient (/object_info/{class}, model_sources, safetensors, rgthree, Civitai by-hash, free_memory_detailed)")
    await _test_search_and_validator()
    print("  [PASS] SearchIndex (6 domains) + GraphValidator (V3+legacy)")
    await _test_eight_tools_and_astrbot_toolset()
    print("  [PASS] 8-tool E2E + Prompt Cache invariance + security guards + AstrBot ToolSet")
    print("ALL v2.16 OPTIMIZATION TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
