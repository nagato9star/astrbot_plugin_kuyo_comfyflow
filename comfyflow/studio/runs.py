"""Studio 画布与配方试跑，共用任务登记、结果轮询和历史保存。"""

from __future__ import annotations

import asyncio
import base64
import random
from dataclasses import dataclass
from pathlib import Path

from ..clients.comfyui import ComfyUIClient, execution_error_message, image_media_type
from ..resources.catalog import selection_error
from ..storage.images import save_image
from ..storage.recipes import RecipeStore, materialize_values, recipe_template
from ..workflows.builder import WorkflowBuilder
from ..workflows.graph import validate_api_workflow, validate_ui_snapshot
from ..workflows.parameters import fill_trigger_words
from ..workflows.registry import ModelFamilyRegistry, WorkflowProfileStore
from ..workflows.slots import apply_slots, detect_slots, parse_lora, resolve_size

_MAX_RUNS = 64


@dataclass
class StudioRuns:
    client: ComfyUIClient
    store: RecipeStore
    builder: WorkflowBuilder
    output_dir: Path
    shared: dict
    families: ModelFamilyRegistry | None
    profiles: WorkflowProfileStore | None
    config_defaults: dict
    auto_trigger_words: bool

    def is_pending(self, pid: str) -> bool:
        return pid in self.shared.get("web_pending_runs", {})

    def _track(self, pid: str, details: dict) -> None:
        pending = self.shared.setdefault("web_pending_runs", {})
        pending[pid] = details
        for old_id in list(pending)[:-_MAX_RUNS]:
            pending.pop(old_id, None)

    async def run_graph(self, body: dict) -> dict:
        name = str(body.get("name") or "").strip()
        wf = validate_api_workflow(body.get("workflow"))
        ui = validate_ui_snapshot(body.get("ui_workflow"), wf)
        front = bool(body.get("front", body.get("priority", True)))
        partial_targets = body.get("partial_execution_targets")
        submit_kwargs: dict = {"ui_workflow": ui}
        if front:
            submit_kwargs["front"] = True
        if isinstance(partial_targets, list) and partial_targets:
            submit_kwargs["partial_execution_targets"] = [str(x) for x in partial_targets if x]
        try:
            prompt_id, error = await self.client.submit_prompt_detail(wf, **submit_kwargs)
        except TypeError:
            prompt_id, error = await self.client.submit_prompt_detail(wf, ui_workflow=ui)
        if error or not prompt_id:
            raise ValueError(error or "ComfyUI 未返回任务编号")
        self._track(prompt_id, {
            "entry": "graph", "workflow": name, "prompt": "", "values": {}, "recipe": {},
        })
        return {"ok": True, "prompt_id": prompt_id}

    async def generate(self, body: dict) -> dict:
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            return {"ok": False, "error": "prompt 不能为空"}
        recipe_name = str(body.get("recipe") or "").strip()
        recipe = self.store.get(recipe_name) if recipe_name else self.store.default()
        if recipe is None:
            return {"ok": False, "error": "还没有配方，请先导入工作流并保存配方"}
        family = self.families.resolve_recipe(recipe) if self.families else None
        explicit_family = str(recipe.get("family") or "").strip()
        has_legacy_route = bool(
            recipe_template(recipe) and (recipe.get("slots") or {}).get("prompt")
        )
        if explicit_family and family is None and not has_legacy_route:
            return {
                "ok": False,
                "error": f"配方引用的模型家族「{explicit_family}」未配置",
            }
        tname = family.workflow if family is not None else recipe_template(recipe)
        if not tname:
            return {"ok": False, "error": "配方没有模型家族，请重新保存配方"}
        try:
            wf = self.builder.load_template(tname)
        except FileNotFoundError:
            return {
                "ok": False,
                "error": f"模型家族使用的工作流「{tname}」不存在，请检查配置",
            }
        if family is not None and self.profiles is not None:
            profile = self.profiles.effective(tname, wf)
            slots = profile.get("slots") or {}
            drop_nodes = list(profile.get("drop_nodes") or [])
        else:
            slots = recipe.get("slots") or detect_slots(wf)
            drop_nodes = list(recipe.get("drop_nodes") or [])
        if not slots.get("prompt"):
            return {"ok": False, "error": f"工作流「{tname}」未指定主提示词节点"}

        seed = body.get("seed")
        if seed is None:
            seed = random.randint(0, 2**31 - 1)
        try:
            seed = int(seed)
        except (TypeError, ValueError):
            return {"ok": False, "error": "seed 必须是整数"}
        if not 0 <= seed <= 2**63 - 1:
            return {"ok": False, "error": "seed 超出允许范围（0 ~ 2^63-1）"}
        defaults = recipe.get("defaults") or {}
        loras = body.get("loras") if "loras" in body else body.get("lora")
        trigger = body.get("trigger_words")
        overrides = {
            "prompt": prompt,
            "seed": seed,
            "artist": body.get("artist"),
            "model": body.get("model"),
            "loras": loras,
            "width": body.get("width"),
            "height": body.get("height"),
            "steps": body.get("steps"),
            "cfg": body.get("cfg"),
            "sampler_name": body.get("sampler_name"),
            "scheduler": body.get("scheduler"),
            "denoise": body.get("denoise"),
            "trigger_words": trigger,
        }
        values = materialize_values(recipe, overrides)
        if trigger is not None:
            values["trigger_words"] = trigger
        elif "trigger_words" in defaults:
            values["trigger_words"] = defaults["trigger_words"]
        values["seed"] = seed
        # 与机器人 comfyui_generate 保持一致：配方没配的项补插件配置默认值（画师/画质/负向等）
        for key, val in self.config_defaults.items():
            if key not in values and val not in (None, "", 0, 0.0, []):
                values["negative" if key == "negative_prompt" else key] = val
        if family is not None and (values.get("model") or values.get("loras")):
            resources = await self.client.generation_resources()
            names = [str(item.get("name")) for item in parse_lora(values.get("loras")) if item.get("name")]
            if names:
                resources = await self.client.selected_lora_metadata(resources, names, require_trusted=self.auto_trigger_words and values.get("trigger_words") is None)
            values = fill_trigger_words(values, resources, self.auto_trigger_words and bool(slots.get("trigger_words")))
            error = selection_error(resources, values, family.name,
                                    getattr(self.client, "resource_family_rules", []))
            if error:
                raise ValueError(error)
        family_name = family.name if family is not None else explicit_family
        if body.get("size"):
            if str(body.get("size")).strip().lower() != "same" and not slots.get("size"):
                raise ValueError(f"工作流「{tname}」未映射画面大小槽位，无法修改画幅")
            values["width"], values["height"] = resolve_size(
                int(values["width"]) if values.get("width") else None,
                int(values["height"]) if values.get("height") else None,
                str(body.get("size")),
                presets=recipe.get("size_presets"),
                family=family_name,
            )
        apply_slots(wf, slots, values, drop_nodes=drop_nodes, family=family_name)
        front = bool(body.get("front", body.get("priority", True)))
        partial_targets = body.get("partial_execution_targets")
        submit_kwargs: dict = {}
        if front:
            submit_kwargs["front"] = True
        if isinstance(partial_targets, list) and partial_targets:
            submit_kwargs["partial_execution_targets"] = [str(x) for x in partial_targets if x]
        if submit_kwargs:
            try:
                pid, err = await self.client.submit_prompt_detail(wf, **submit_kwargs)
            except TypeError:
                pid, err = await self.client.submit_prompt_detail(wf)
        else:
            pid, err = await self.client.submit_prompt_detail(wf)
        if err or not pid:
            return {"ok": False, "error": err or "ComfyUI 未返回任务编号"}
        self._track(pid, {
            "values": {
                k: values.get(k)
                for k in ("model", "loras", "width", "height", "steps", "cfg", "sampler_name", "scheduler", "denoise", "trigger_words", "seed")
            },
            "recipe": recipe,
            "family": family_name,
            "workflow": tname,
            "slots": slots,
            "drop_nodes": drop_nodes,
            "prompt": prompt,
        })
        return {"ok": True, "prompt_id": pid, "wait_timeout": getattr(self.client, "timeout", 300)}

    async def poll(self, pid: str, *, preview: bool = False) -> dict:
        if not pid:
            return {"ok": False, "error": "缺少 pid"}
        cache = self.shared.setdefault("web_result_cache", {})
        locks = self.shared.setdefault("web_result_locks", {})
        holder = locks.setdefault(pid, {"lock": asyncio.Lock(), "users": 0})
        holder["users"] += 1
        try:
            async with holder["lock"]:
                saved = cache.get(pid)
                if not saved and not preview:
                    history = await asyncio.to_thread(self.store.history_get, pid) or {}
                    if history.get("local_path") and history.get("filename"):
                        local = Path(history["local_path"]).resolve()
                        if local.is_relative_to(self.output_dir.resolve()):
                            saved = {"path": str(local), "filename": history["filename"]}
                if saved and not preview:
                    try:
                        content = await asyncio.to_thread(Path(saved["path"]).read_bytes)
                        cache[pid] = saved
                        payload = await asyncio.to_thread(self._image_result, saved["filename"], content)
                        return payload
                    except OSError:
                        cache.pop(pid, None)
                result = await self._generate_result(pid, preview=preview)
                path = result.pop("_local_path", None)
                if path:
                    cache[pid] = {"path": path, "filename": result["filename"]}
                return result
        finally:
            holder["users"] -= 1
            for old_pid in list(cache)[:-_MAX_RUNS]:
                cache.pop(old_pid, None)
            for old_pid in list(locks):
                if len(locks) <= 128:
                    break
                if not locks[old_pid]["users"]:
                    locks.pop(old_pid, None)

    def _progress_snapshot(self, pid: str) -> dict:
        snap_fn = getattr(self.client, "get_execution_snapshot", None)
        if callable(snap_fn):
            try:
                snap = snap_fn(pid)
                if isinstance(snap, dict) and snap:
                    return snap
            except Exception:
                pass
        prog_fn = getattr(self.client, "execution_progress", None)
        if callable(prog_fn):
            try:
                prog = prog_fn(pid)
                if isinstance(prog, dict):
                    return prog
            except Exception:
                pass
        return {}

    async def _generate_result(self, pid: str, *, preview: bool = False) -> dict:
        if hasattr(self.client, "wait_for_history"):
            entry, _ = await self.client.wait_for_history(pid, timeout=min(5.0, self.client.timeout))
        else:
            entry = await self.client.get_history_entry(pid)
        if entry is None:
            progress = self._progress_snapshot(pid)
            payload: dict = {"ok": True, "done": False, "progress": progress}
            if preview and hasattr(self.client, "get_execution_preview"):
                try:
                    live_prev = self.client.get_execution_preview(pid)
                    if live_prev and live_prev[0]:
                        prev_bytes, prev_meta = live_prev
                        payload["preview_data_url"] = (
                            f"data:{image_media_type(prev_bytes, 'preview.webp')};base64,"
                            + base64.b64encode(prev_bytes).decode("ascii")
                        )
                        if prev_meta:
                            payload["preview_meta"] = prev_meta
                except Exception:
                    pass
            return payload
        st = entry.get("status") or {}
        if st.get("status_str") == "error":
            pending_runs = self.shared.get("web_pending_runs") or {}
            pending_runs.pop(pid, None)
            snap = self._progress_snapshot(pid)
            err_payload: dict = {"ok": True, "done": True, "error": execution_error_message(st)}
            if snap.get("failure_kind"):
                err_payload["failure_kind"] = snap["failure_kind"]
            return err_payload
        if st.get("completed") is False:
            return {"ok": True, "done": False, "progress": self._progress_snapshot(pid)}
        images = []
        for node_out in (entry.get("outputs") or {}).values():
            images.extend(node_out.get("images") or [])
        if not images:
            pending_runs = self.shared.get("web_pending_runs") or {}
            pending = pending_runs.pop(pid, {})
            if pending.get("entry") == "graph" and st.get("completed"):
                return {"ok": True, "done": True, "message": "执行完成，无图片输出"}
            return {"ok": True, "done": True, "error": "执行完成但无输出图片"}
        img = next((item for item in images if item.get("type", "output") == "output"), images[-1])
        preview_spec = "webp;75" if preview else None
        if preview_spec:
            try:
                preview_content = await self.client.download_image(
                    img["filename"],
                    img.get("subfolder", ""),
                    preview=preview_spec,
                    image_type=img.get("type", "output"),
                )
            except TypeError:
                preview_content = None
            if preview_content:
                img_result = await asyncio.to_thread(self._image_result, img["filename"], preview_content)
                return {**img_result, "is_preview": True}
        content = await self.client.download_image(
            img["filename"], img.get("subfolder", ""), image_type=img.get("type", "output")
        )
        if not content:
            return {"ok": True, "done": True, "error": f"图片下载失败: {img['filename']}"}
        try:
            local_path = await asyncio.to_thread(save_image, self.output_dir, img["filename"], content)
        except (ValueError, OSError) as e:
            return {"ok": True, "done": True, "error": f"图片本地保存失败: {e}"}
        pending_runs = self.shared.get("web_pending_runs") or {}
        pending = pending_runs.get(pid) or {}
        recipe = pending.get("recipe") or {}
        values = pending.get("values") or {}
        if pending or await asyncio.to_thread(self.store.history_get, pid) is None:
            await asyncio.to_thread(
                self.store.save_history,
                {
                    "prompt_id": pid,
                    "entry": pending.get("entry") or "recipe",
                    "family": pending.get("family") or recipe.get("family") or "",
                    "recipe": recipe.get("name"),
                    "recipe_id": recipe.get("id"),
                    "workflow": pending.get("workflow") or recipe_template(recipe),
                    "slots": pending.get("slots") or recipe.get("slots") or {},
                    "drop_nodes": pending.get("drop_nodes") or recipe.get("drop_nodes") or [],
                    "prompt": pending.get("prompt") or "",
                    "values": {
                        k: v
                        for k, v in values.items()
                        if v is not None and (v != "" or k == "trigger_words") and (v != [] or k == "loras")
                    },
                    "filename": img["filename"],
                    "local_path": str(local_path),
                },
            )
        pending_runs.pop(pid, None)
        img_result = await asyncio.to_thread(self._image_result, img["filename"], content)
        return {**img_result, "_local_path": str(local_path)}

    @staticmethod
    def _image_result(filename: str, content: bytes) -> dict:
        return {"ok": True, "done": True, "filename": filename,
                "data_url": f"data:{image_media_type(content, filename)};base64," + base64.b64encode(content).decode("ascii")}
