"""解析 ComfyUI 节点目录，保留标准加载器接受的模型路径。"""

from __future__ import annotations

from .lora_metadata import MODEL_EXTS

_INPUT_TARGETS = {
    "unet_name": "unet_name",
    "ckpt_name": "unet_name",
    "lora_name": "lora_name",
    "clip_name": "clip_name",
    "vae_name": "vae_name",
}
_NATIVE_MODEL_LOADERS = ("UNETLoader", "CheckpointLoaderSimple", "CheckpointLoader")


def _model_path_key(name: str) -> str:
    """仅合并路径分隔符不同的别名，保留文件名的原始大小写。"""
    return name.replace("\\", "/")


def model_names(names: list[str]) -> list[str]:
    unique = {}
    for name in names:
        unique.setdefault(_model_path_key(name), name)
    return list(unique.values())


def model_metadata(metadata: dict, names: list[str]) -> dict:
    by_path = {_model_path_key(name): info for name, info in metadata.items()}
    return {
        name: metadata.get(name, by_path[_model_path_key(name)])
        for name in names if _model_path_key(name) in by_path
    }


def node_resource_snapshot(obj: dict) -> tuple[dict[str, list[str]], set[str]]:
    """一次遍历同时收集资源和实际出现的目录，区分缺失字段与空枚举。"""
    out = {field: [] for field in _INPUT_TARGETS.values()}
    seen = {field: set() for field in out}
    available = set()

    def append_options(target: str, spec, *, nested: bool = False) -> None:
        if not isinstance(spec, list) or not spec or not isinstance(spec[0], list):
            return
        # rgthree 的嵌套选项仅作补充，不能据此清空已有的完整目录。
        if not nested:
            available.add(target)
        for name in spec[0]:
            if not isinstance(name, str) or not name or name in seen[target]:
                continue
            if nested and not name.casefold().endswith(MODEL_EXTS):
                continue
            seen[target].add(name)
            out[target].append(name)

    for node_type in dict.fromkeys((*_NATIVE_MODEL_LOADERS, *obj)):
        info = obj.get(node_type)
        if not isinstance(info, dict):
            continue
        inputs = info.get("input") or {}
        for section in (inputs.get("required"), inputs.get("optional")):
            if not isinstance(section, dict):
                continue
            for field, target in _INPUT_TARGETS.items():
                if field in section:
                    append_options(target, section[field])

    loader = obj.get("Power Lora Loader (rgthree)") or {}
    for key, spec in loader.get("input", {}).get("required", {}).items():
        if "lora" not in key.lower():
            continue
        if isinstance(spec, dict):
            for field, nested_spec in spec.items():
                if "lora" in field.lower():
                    append_options("lora_name", nested_spec, nested=True)
        else:
            append_options("lora_name", spec, nested=True)
    out["unet_name"] = model_names(out["unet_name"])
    return out, available
