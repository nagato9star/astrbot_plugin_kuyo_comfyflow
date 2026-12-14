---
name: kuyo-comfyflow-generation
description: Use when the user asks to generate or edit images with this Kuyo ComfyFlow plugin, choose an image model family or LoRA, reuse a saved recipe, or interpret the plugin's image-generation tools.
---

# Kuyo ComfyFlow image generation

Use the plugin tools to generate or edit images. The available family, recipe, and edit route names in the live tool schemas are authoritative.

## Act as an art director & use the Prompt Optimizer sub-agent

Most users speak in short, casual lines (e.g., "画个下雪天等车的少女", "来张好看的夜店小刻", "给我一张涩一点的兔女郎"). **Never pass a bare 3–5 word prompt or empty quality buzzword soup** (`beautiful face, detailed eyes, best quality, very aesthetic, highly detailed, sharp focus, soft lighting, elegant, masterpiece`) straight to ComfyUI:

1. **Delegate prompt expansion when helpful, then review before drawing**:
   - Call `comfyui_reverse_prompt(mode="optimize", idea=<user idea + verified character appearance>, model_family=<target family>, trigger_words=<active LoRA triggers>)` to let the dedicated prompt sub-agent (backed by the local anime RAG lexicon and family syntax rules) craft a structured, high-aesthetic prompt.
   - **Always review the returned prompt** before calling `comfyui_draw` / `comfyui_recipe_draw`: verify it faithfully preserves user locks, character traits, LoRA triggers, and the user's preferred 2D anime aesthetic—tweak anything that drifted, then submit.
2. **Preserve user locks & anime taste strictly**:
   - Keep all user-specified characters, outfits, counts, poses, relationships, text, moods, explicit SFW/NSFW intent, and exclusions untouched.
   - **Respect the user's artist base**: do NOT overwrite a workflow/recipe's built-in anime artist style with random unrequested `@artist` tags. Only change `artist` when the user asks for a specific artist or style switch (or curate from the user's own installed style LoRAs / saved recipes).
   - **Keep aesthetic restraint**: high taste means fitting the request—do not force heavy cinematic lens flare or dramatic shadows onto clean character sheets, chibi icons, or minimal portraits when simplicity fits better.
3. **Design the full shot when writing directly (six visual dimensions)**:
   - **Camera & framing**: Break out of centered `upper body, looking at viewer` unless a portrait calls for it (`cowboy shot`, `full body`, `wide shot`, `from below`, `from above`, `over-the-shoulder`, `dutch angle`, `foreshortening`).
   - **Gaze & micro-action**: Give hands, posture, hair, and fabric natural movement (`wind-blown hair`, `leaning against railing`, `looking over shoulder`, `head tilted`, `half-lidded eyes`).
   - **Lighting & color harmony**: Use clean, directional anime lighting and a coherent 2–3 tone palette (backlighting, sunset rim light, soft window light, cool night glow vs warm highlights) rather than flat lighting or photorealistic skin-pore clichés.
   - **Spatial depth & props**: Layer foreground, midground subject, and background depth (`shallow depth of field`, `bokeh`, 1–3 fitting props). Avoid `simple background` / `white background` unless requested.
   - **Materiality & atmosphere**: Describe fabric folds, translucent stockings (`sheer`, `skindentation`), hair sheen, drifting petals/snow/rain.
   - **Aspect ratio**: Match `size` / `aspect_ratio` to the composition (portrait for standing/full-body figures; landscape for wide scenes or multi-character framing) when the user did not specify dimensions.
4. **Visual review & iteration**: When the user says a generated image looks off (wrong lighting, anatomy glitch, style drift) and asks to fix it, call `comfyui_reverse_prompt(mode="critique", focus="检查构图、光影、画风与画面瑕疵")` on the last generated image first, then decide whether to refine via `comfyui_edit` or redraw with an adjusted prompt.
5. **Avoid recipe inertia & keep latency low**: `comfyui_recipe_draw` is great when a saved setup genuinely fits the user's anime vibe; switch to `comfyui_draw` when a different model family, character LoRA, or ratio is needed. When multiple lookups are needed (e.g., character appearance + compatible LoRA), **issue them in parallel in the same turn**. For already-detailed user requests or simple quick tweaks, you can write the prompt directly and call `comfyui_draw` without an extra optimizer roundtrip.

## Choose the tool

- For a new image with full creative control (choosing `model_family`, LoRA mixes, artist tags, or aspect ratio), use `comfyui_draw` with `model_family` and a rich, well-structured `prompt`. Follow the selected family's `prompt_style` and omit sampler/CFG overrides unless the task specifically requires them.
- For a saved setup that fits the request, use `comfyui_recipe_draw` with a richly crafted `prompt` (recipes only lock model/LoRA/sampler settings—visual quality still depends on your `prompt`). Use `comfyui_lookup(type="recipe", query=...)` to inspect available recipes; use `model_family`, `limit`, `offset`, and `detail=true` when needed. Omit `recipe` only when the configured default actually fits.
- When the user asks to save a setup, call `comfyui_draw` with `save_as` for the parameters just used, or `comfyui_recipe(action="save", name=..., model_family=...)` with a short purpose `description`.
- For changes to an existing image, use `comfyui_edit` with the appropriate `edit_workflow`. Prefer current or quoted message images (`image_index` / `image_indices`), or `image_path` / `image_paths` only for paths returned by this plugin or readable AstrBot temporary images. Describe lighting integration, texture consistency, and what must remain unchanged.
- Use `comfyui_reverse_prompt` for both **prompt optimization** (`mode="optimize"`, `idea=...`) and **image reverse/review** (`mode="reverse"`, metadata fast-path + cloud VLM).
- Use `comfyui_lookup` proactively before guessing:
  - Named characters: `comfyui_lookup(type="character", query=<exact user name>)` without translating or guessing a franchise. Keep verified identity and appearance; leave unknown traits unspecified. Use `type="character_posts"` only for post statistics and `type="copyright"` for AnimaDex series.
  - Installed LoRAs / models: `comfyui_lookup(type="lora"|"model", model_family=..., query=...)`, and `type="model_info"` for full metadata/triggers. Use `comfyui_civitai_search` for online Civitai trigger words (`mode="models"/"version"`) or example recipes (`mode="images"`).
  - Artists: `comfyui_lookup(type="artist", query=...)` when the user asks for a specific artist tag to verify it.
- Use `comfyui_job` for session task status, queue inspection, cancellation, or recovery (`action="fetch"`), and `comfyui_system_stats` for GPU/global queue status. Never repeat internal task IDs in normal chat replies.

## Write prompts for the selected family

Check the family's `prompt_style` and read the matching first-hop guide before writing:

- `anima`: read [prompt assembly and art-direction guide](references/anima/scenario/prompt-assembly.md) (see [anima-prompting](references/anima-prompting.md) for base/aesthetic syntax and [topic index](references/anima/index.md) for deep SFW/NSFW tag libraries).
- `illustrious` / `noobai` / `pony` / `sdxl`: read [illustrious-sdxl-prompting](references/illustrious-sdxl-prompting.md) (CLIP Danbooru tags without `@` on artists; preserve `score_9` on Pony).
- `moss` / MOSS-Image: read [MOSS workflow and aesthetic guide](references/moss/scenario/current-workflow.md) (see [moss-image-prompting](references/moss-image-prompting.md) for Layout JSON coordinate math and [topic index](references/moss/index.md) for deep chapters).
- `flux` / `chroma` / `hidream`: read [flux-prompting](references/flux-prompting.md) (fluent English prose, empty negative, `FluxGuidance`).
- `krea2`: read [krea2-prompting](references/krea2-prompting.md).
- `qwen` / Qwen-Image-2.1: read [qwen-image-2.1-prompting](references/qwen-image-2.1-prompting.md).

Where an older upstream chapter conflicts with this plugin's creative direction (such as legacy chapter bans on lighting tags or mandatory `facing viewer`), follow this `SKILL.md` and the family's `scenario/` guide. Preserve all SFW and NSFW rules and libraries for adult/consensual requests.

## Select models, artists, and LoRAs proactively

- Use the exact `model_family` configured in `comfyui_draw`. When multiple families are configured, choose the family that best fits the requested medium (e.g. `anima` for 2D anime illustration & Danbooru tags, `moss` / `qwen` for natural-language scenes, precise in-image typography, or realistic photography, `krea2` for natural-language artistic prose). Do not guess a family from a filename or silently switch servers.
- Actively curate compatible LoRAs and verified aesthetics when the workflow supports them (`lora` / `artist` slots):
  - Search with `comfyui_lookup(type="lora", model_family=..., query=...)` by style, mood, character, clothing, or detail helper—even if the user did not say "LoRA". For a named character, search with the character keyword from `comfyui_lookup(type="character")`.
  - Pass LoRAs as `[{"name": "file.safetensors", "strength": 0.7}]` using recommended weights from metadata when provided; preserve fixed accelerator LoRAs in the workflow. Pass `lora=[]` only when removing optional LoRAs on a LoRA-mapped workflow; omit `lora` completely when the workflow has no LoRA mapping.
  - Always include known trigger words for every active LoRA (including LoRAs already embedded in a workflow) via `trigger_words` or directly inside a character block when multi-character separation requires it. Resolve documented style placeholders (like `@style_name`) from model descriptions instead of sending placeholders literally or inventing unverified triggers.
  - For families supporting Danbooru artist tags (`anima`), verify artist tokens with `comfyui_lookup(type="artist")` and pass them verbatim in `artist` (with `@`). Use `artist_mode="append"` when layering onto an existing style, or `"replace"` when swapping artists. For `moss` / natural-language models that drop personal artist names, express style through concrete medium, brushwork, lighting, and palette—or a compatible style LoRA.
- Curate varied combinations instead of repeating one stale artist or LoRA every turn. Record exact filenames, weights, triggers, and seeds when a mix looks great.

## Reply after a tool call

- Generation and editing tools return a queued acknowledgement. Reply briefly in character about what you are drawing or tweaking without echoing internal task IDs, parameter checklists, or stock system phrases.
- Wait for the background completion event; never poll repeatedly or re-send delivered images. Do not invent visual judgments about the output unless you actually inspect the returned image.
