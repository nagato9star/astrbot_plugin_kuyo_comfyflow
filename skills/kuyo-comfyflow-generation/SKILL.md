---
name: kuyo-comfyflow-generation
description: Use when the user asks to generate or edit images with this Kuyo ComfyFlow plugin, write or refine visual prompts, diagnose composition or lighting, choose an image model family or LoRA, reuse a saved recipe, inspect ComfyUI nodes/workflows/VRAM, or interpret the plugin's image-generation tools.
---

# Kuyo ComfyFlow Image Generation (v2.16 — 8-Tool Surface)

Use the plugin's 8 clean tools to generate, edit, inspect, and iterate on images. Live `model_family` and `edit_workflow` enums in tool schemas are authoritative.

## Act as an Art Director & Use the Prompt Sub-Agent

Most users speak in short, casual lines (e.g., "画个下雪天等车的少女", "来张好看的夜店小刻", "给我一张涩一点的兔女郎"). **Never pass a bare 3–5 word prompt or empty quality buzzword soup** (`beautiful face, detailed eyes, best quality, very aesthetic, highly detailed, sharp focus, soft lighting, elegant, masterpiece`) straight to ComfyUI:

1. **Delegate prompt expansion when helpful, then review before drawing**:
   - Call `comfyui_prompt(mode="optimize", idea=<user idea + verified character appearance>, model_family=<target family>, trigger_words=<active LoRA triggers>)` to let the prompt sub-agent (backed by the local anime RAG lexicon and family syntax rules) craft a structured, high-aesthetic prompt.
   - **Always review the returned prompt** before calling `comfyui_draw`: verify it faithfully preserves user locks, character traits, LoRA triggers, and the user's preferred 2D anime aesthetic—tweak anything that drifted, then submit.
2. **Preserve user locks & anime taste strictly**:
   - Keep all user-specified characters, outfits, counts, poses, relationships, text, moods, explicit SFW/NSFW intent, and exclusions untouched.
   - **Respect the user's artist base**: do NOT overwrite a workflow/recipe's built-in anime artist style with random unrequested `@artist` tags. Only change `artist` when the user asks for a specific artist or style switch (or curate from the user's installed style LoRAs / saved recipes).
   - **Keep aesthetic restraint**: high taste means fitting the request—do not force heavy cinematic lens flare or dramatic shadows onto clean character sheets, chibi icons, or minimal portraits when simplicity fits better.
3. **Use [Prompt Craft](references/prompt-craft/index.md) for direct writing and review**. Start with the [short field guide](references/prompt-craft/guide.md). Pick the decisive instant, value hierarchy, light direction, camera and scale, color accents, visible material response and final focal point. For a simple request, express only the choices that matter. Translate into the selected family's syntax below.
   - Read topics relative to `references/prompt-craft/references/`: `entry.md` for a draft, `multi-character.md` for ownership and contact, `action-and-motion.md` for poses, `medium-and-optics.md` for reflections, `graphic-design.md` for type, `storyboard-and-continuity.md` for panels. Use `reverse-engineer.md` for reference analysis and `symptoms.md` for corrections.
   - Before submitting, check count, hand contacts, framing, light consistency, exact lettering and triggers. Match aspect ratio to the shot when unspecified. Treat upstream examples as optional visual advice. User constraints, plugin tools, workflow slots and local family rules take priority. Use native Layout only on supported routes.
4. **Visual review & iteration**:
   - When the user says a generated image looks off (wrong lighting, anatomy glitch, style drift) and asks to fix it, call `comfyui_prompt(mode="critique", focus="检查构图、光影、画风与画面瑕疵")` on the last generated image (or `comfyui_job(action="preview")` if using a vision-capable model to inspect a WebP thumbnail directly—never re-send preview images to the user), then decide whether to refine via `comfyui_edit` or redraw with `comfyui_draw`.
5. **Parallelize lookups & keep latency low**:
   - When multiple independent lookups are needed (e.g., character appearance via `comfyui_tags` + compatible LoRAs via `comfyui_assets`), **issue them in parallel in the same turn**.
   - For already-detailed user requests or simple quick tweaks, write the prompt directly and call `comfyui_draw` without an extra optimizer roundtrip.

## Choose the Right Tool (8-Tool Surface)

| Tool | Purpose | Key Usage Notes |
|---|---|---|
| `comfyui_draw` | **Text-to-image (free OR recipe-based)** | Pass `model_family` for free generation OR `recipe="<name>"` to load a saved recipe (selective overrides like `size`, `seed`, `lora`, `steps`, `cfg` still work!). Supports `priority=true` (jump queue) and `partial_nodes=[...]` for fast draft/subgraph runs. |
| `comfyui_edit` | **Image-to-image / inpainting / multi-ref edit** | Requires configured `edit_workflow`. Uses current/quoted message images (`image_index`/`image_indices`), last generated image, or `image_path`/`image_paths`. Supports `mask_path`/`mask_index` for inpainting and `priority=true`. Describe lighting integration, texture match, and invariants. |
| `comfyui_prompt` | **Prompt optimize, reverse-engineer & visual critique** | `mode="optimize"` (`idea=...`), `mode="reverse"` (PNG metadata fast-path + VLM), `mode="critique"` (5-section visual QA). |
| `comfyui_assets` | **Local ComfyUI asset search & deep inspection** | Search across `kind="model"\|"lora"\|"clip"\|"vae"\|"embedding"\|"folder"\|"node"\|"workflow"\|"all"`. Supports multi-token, bilingual aliases (`赛璐璐`/`水彩`/`光影`), and LoRA trigger search. Use `detail=true` for full safetensors metadata/hashes/triggers (`lora`/`model`), fast `/object_info/{class}` node specs (`node`), or compact slot+defaults summary (`workflow`). |
| `comfyui_tags` | **External character, artist, copyright & Civitai lookup** | `type="character"` (pass exact user name, never self-translate!), `character_posts`, `artist`, `copyright`, `civitai_images`, `civitai_models`, `civitai_version`, `civitai_by_hash` (100% exact LoRA trigger lookup using `model_hash` from `comfyui_assets(detail=true)`!). |
| `comfyui_recipe` | **Manage saved recipes** | `action="list"` (searchable by `query`/`model_family`), `action="get"` (compact details), `action="save"`, and admin-gated `action="delete"`. To draw with a recipe, pass `recipe` to `comfyui_draw`. |
| `comfyui_job` | **Track, cancel, browse history, fetch or preview jobs** | `action="status"` (live WS node/step/percent progress—**never loop-poll**), `queue`, `cancel`, `history` (filterable by `query`/`status`/`model_family`, shows prompt snippet & duration), `fetch` (recover files), `preview` (compact WebP thumbnail for internal review only). |
| `comfyui_server` | **System telemetry, workflow pre-flight validation & admin ops** | Always enabled: `action="stats"` (GPU VRAM, `torch_vram_free`, queue depth, server capabilities) and `action="validate_workflow"` (fast pre-flight check of classes, links, combo values & ranges before submitting custom graphs). Admin-gated (`allow_llm_unsafe_tools`): `free_memory` (reports freed VRAM), `upload_file`, `logs`, `clear_queue`. |

## Write Prompts for the Selected Family

Check the family's `prompt_style` and read the matching first-hop guide before writing:

- `anima`: read [prompt assembly and art-direction guide](references/anima/scenario/prompt-assembly.md) (see [anima-prompting](references/anima-prompting.md) for base/aesthetic syntax and [topic index](references/anima/index.md) for deep SFW/NSFW tag libraries).
- `illustrious` / `noobai` / `pony` / `sdxl`: read [illustrious-sdxl-prompting](references/illustrious-sdxl-prompting.md) (CLIP Danbooru tags without `@` on artists; preserve `score_9` on Pony).
- `moss` / MOSS-Image: read [MOSS workflow and aesthetic guide](references/moss/scenario/current-workflow.md) (see [moss-image-prompting](references/moss-image-prompting.md) for Layout JSON coordinate math and [topic index](references/moss/index.md) for deep chapters).
- `flux` / `chroma` / `hidream`: read [flux-prompting](references/flux-prompting.md) (fluent English prose, empty negative, `FluxGuidance`).
- `krea2`: read [krea2-prompting](references/krea2-prompting.md).
- `qwen` / Qwen-Image-2.1: read [qwen-image-2.1-prompting](references/qwen-image-2.1-prompting.md).

Where an older upstream chapter conflicts with this plugin's creative direction (such as legacy chapter bans on lighting tags or mandatory `facing viewer`), follow this `SKILL.md` and the family's `scenario/` guide. Preserve all SFW and NSFW rules and libraries for adult/consensual requests.

## Optimal End-to-End Workflows

1. **Discovering LoRAs & Trigger Words (1–2 turns)**:
   - Call `comfyui_assets(kind="lora", model_family=<family>, query=<style/character/concept>)`. Compact results already include `weight` and `triggers`.
   - If triggers are missing or you need full notes/specs, call `comfyui_assets(kind="lora", query=<exact filename>, detail=true)` to inspect live safetensors metadata + `model_hash`.
   - If `model_hash` is returned and triggers are still empty, call `comfyui_tags(type="civitai_by_hash", hash=<model_hash>)` for exact version match. Never hallucinate triggers.
   - Pass LoRAs as `[{"name": "file.safetensors", "strength": 0.7}]` using recommended weights; pass `lora=[]` only to disable optional LoRAs on a LoRA-mapped workflow.
2. **Recipe-Based Drawing with Selective Overrides (1–2 turns)**:
   - Call `comfyui_recipe(action="list", query=...)` if recipe name is unknown.
   - Call `comfyui_draw(recipe="<name>", prompt=<rich prompt>, size=...)`—you can still override `seed`, `size`, `lora`, or `steps` without leaving recipe mode!
3. **Custom Workflow Inspection & Pre-Flight Validation**:
   - Inspect mapped slots & defaults cleanly via `comfyui_assets(kind="workflow", query=<name>, detail=true)` (never dump raw JSON).
   - Inspect a specific node's inputs/enums/tooltips via `comfyui_assets(kind="node", query=<ClassName>, detail=true)`.
   - Validate custom/edited workflow JSON via `comfyui_server(action="validate_workflow", workflow=...)` before submitting.
4. **Structured Error Recovery**:
   - `NOT_FOUND` / `AMBIGUOUS_MATCH` / `FAMILY_MISMATCH`: pick directly from the returned `error.candidates` in 1 retry—no extra search turn needed.
   - `WORKFLOW_INVALID`: fix the exact `{node_id, input, valid_sample}` reported in `error.details`.
   - `OOM_ERROR`: if admin-gated `free_memory` is available, call `comfyui_server(action="free_memory", unload_models=true)` and lower `megapixels` or resolution before retrying once; otherwise advise the user cleanly.
   - `SUBMIT_UNCERTAIN` (`POST /prompt` read timeout): **HARD RULE — NEVER auto-resubmit!** Call `comfyui_job(action="queue")` first to verify whether ComfyUI accepted the job.

## Reply After a Tool Call (No-Poll Contract)

- `comfyui_draw` and `comfyui_edit` return a compact JSON queued receipt with `internal.do_not_echo=true`. Reply briefly in character about what you are drawing or tweaking without echoing internal task IDs (`C000...` / `prompt_id`), raw JSON keys, or stock system phrases.
- **Never loop-poll `comfyui_job(action="status")`**—the background queue automatically delivers finished images and wakes you up. Only call `comfyui_job(action="status")` when the user explicitly asks for progress.
- Do not invent visual judgments about the output unless you actually inspect the returned image (`comfyui_prompt(mode="critique")` or `comfyui_job(action="preview")`).
