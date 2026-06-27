"""
image_gen_server.py

MCP server exposing image generation via OpenAI-compatible and MiniMax APIs.
"""

import asyncio
import base64
import sys
import uuid
from pathlib import Path

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.constants import GENERATED_IMAGES_DIR

server = Server("image_gen")


@server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="generate_image",
            description="Generate an image using an image-capable model (e.g. gpt-image-1)",
            inputSchema={
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "Image description prompt"},
                    "model": {"type": "string", "description": "Model name (auto-detects if omitted)"},
                    "size": {"type": "string", "description": "Image size (default 1024x1024)"},
                    "quality": {"type": "string", "description": "Quality: low, medium, high, auto (default medium)"},
                    "aspect_ratio": {"type": "string", "description": "Aspect ratio for MiniMax image-01: 1:1, 16:9, 4:3, 3:2, 2:3, 3:4, 9:16, 21:9. Default 1:1."},
                    "n": {"type": "integer", "description": "Number of images 1-9 (MiniMax image-01 only). Default 1."},
                    "seed": {"type": "integer", "description": "Seed for reproducibility (MiniMax image-01 only)."},
                    "prompt_optimizer": {"type": "boolean", "description": "Auto-optimize prompt (MiniMax image-01 only). Default false."},
                },
                "required": ["prompt"],
            },
        )
    ]


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    if name != "generate_image":
        return [TextContent(type="text", text=f"Unknown tool: {name}")]

    prompt = arguments.get("prompt", "")
    model_spec = arguments.get("model", "")
    size = arguments.get("size", "1024x1024")
    quality = arguments.get("quality", "medium")

    if not prompt:
        return [TextContent(type="text", text="Error: Image prompt is required")]

    try:
        import httpx
        from src.settings import load_settings, get_setting
        from src.ai_interaction import _resolve_model

        if not get_setting("image_gen_enabled", True):
            return [TextContent(type="text", text="Error: Image generation is disabled by the administrator.")]

        _settings = load_settings()

        if not model_spec:
            model_spec = _settings.get("image_model", "")
        if quality == "medium" and _settings.get("image_quality"):
            quality = _settings["image_quality"]

        # Auto-detect best available image model
        if not model_spec:
            for candidate in ("image-01", "gpt-image-1.5", "gpt-image-1", "dall-e-3"):
                try:
                    _resolve_model(candidate)
                    model_spec = candidate
                    break
                except ValueError:
                    continue
            if not model_spec:
                return [TextContent(type="text", text="Error: No image model found. Configure one in Admin.")]

        # Try resolving the specified model; fall back to auto-detect if it fails
        try:
            url, model_id, headers = _resolve_model(model_spec)
        except ValueError:
            model_spec = ""
            for candidate in ("image-01", "gpt-image-1.5", "gpt-image-1", "dall-e-3"):
                try:
                    url, model_id, headers = _resolve_model(candidate)
                    model_spec = candidate
                    break
                except ValueError:
                    continue
            if not model_spec:
                return [TextContent(type="text", text=f"Error: Model '{arguments.get('model', '')}' not found and no image model available. Configure one in Admin.")]

        base_url = url.replace("/chat/completions", "").replace("/v1/messages", "").rstrip("/")
        is_minimax = "minimax.io" in url or "minimaxi.com" in url or "minimax" in model_id.lower()

        # ── MiniMax image-01 path ──
        if is_minimax:
            # Ensure /v1 is not duplicated — base_url may already end with /v1
            img_base = base_url[:-3] if base_url.endswith("/v1") else base_url
            images_url = img_base + "/v1/image_generation"
            aspect_ratio = arguments.get("aspect_ratio", "1:1")
            valid_ratios = {"1:1", "16:9", "4:3", "3:2", "2:3", "3:4", "9:16", "21:9"}
            if aspect_ratio not in valid_ratios:
                aspect_ratio = "1:1"
            n = min(max(int(arguments.get("n", 1)), 1), 9)
            seed = arguments.get("seed")
            prompt_optimizer = arguments.get("prompt_optimizer", False)

            if len(prompt) > 1500:
                prompt = prompt[:1500]

            payload = {
                "model": "image-01",
                "prompt": prompt,
                "aspect_ratio": aspect_ratio,
                "response_format": "base64",
                "n": n,
                "prompt_optimizer": prompt_optimizer,
            }
            if seed is not None:
                payload["seed"] = seed

            timeout_val = 120.0 if n > 3 else 60.0

            async with httpx.AsyncClient(timeout=httpx.Timeout(connect=30.0, read=timeout_val, write=30.0, pool=30.0)) as client:
                resp = await client.post(images_url, json=payload, headers=headers)

                if resp.status_code != 200:
                    error_text = resp.text[:500]
                    return [TextContent(type="text", text=f"Error: MiniMax image generation failed ({resp.status_code}): {error_text}")]

                data = resp.json()
                base_resp = data.get("base_resp", {})
                status_code = base_resp.get("status_code", -1)

                if status_code == 1002:
                    return [TextContent(type="text", text="Error: MiniMax rate limit (1002). Wait 60s and retry.")]
                if status_code == 2056:
                    return [TextContent(type="text", text="Error: MiniMax 5-hour quota exhausted (2056). Try later.")]
                if status_code == 1026:
                    return [TextContent(type="text", text="Error: MiniMax rejected prompt — sensitive content (1026).")]
                if status_code == 2045:
                    return [TextContent(type="text", text="Error: MiniMax growth limit (2045). Wait 30s and retry.")]
                if status_code in (1004, 2049):
                    return [TextContent(type="text", text="Error: MiniMax authentication failed. Check API key.")]
                if status_code != 0:
                    return [TextContent(type="text", text=f"Error: MiniMax error {status_code}: {base_resp.get('status_msg', 'unknown')}")]

                images_data = data.get("data", {}).get("image_base64", [])
                if not images_data:
                    return [TextContent(type="text", text="Error: No images returned from MiniMax")]

                img_dir = Path(GENERATED_IMAGES_DIR)
                img_dir.mkdir(parents=True, exist_ok=True)

                _pub_base = (get_setting("app_public_url", "") or "").rstrip("/")
                saved_urls = []

                for i, b64 in enumerate(images_data):
                    filename = f"{uuid.uuid4().hex[:12]}.png"
                    img_path = img_dir / filename
                    img_path.write_bytes(base64.b64decode(b64))
                    image_url = f"{_pub_base}/api/generated-image/{filename}"
                    saved_urls.append(image_url)

                    if i == 0:
                        try:
                            from src.database import SessionLocal, GalleryImage
                            db = SessionLocal()
                            db.add(GalleryImage(
                                id=str(uuid.uuid4()),
                                filename=filename,
                                prompt=prompt,
                                model="image-01",
                                size=aspect_ratio,
                                quality="standard",
                            ))
                            db.commit()
                            db.close()
                        except Exception:
                            pass

                result = (
                    f"Generated {len(images_data)} image(s) for: {prompt[:100]}\n"
                    f"Direct link: {saved_urls[0]}\n"
                    f"model: image-01\naspect_ratio: {aspect_ratio}\nn: {len(images_data)}"
                )
                if len(images_data) > 1:
                    result += f"\nall_links: {', '.join(saved_urls)}"
                return [TextContent(type="text", text=result)]

        # ── OpenAI-compatible path ──
        is_gpt_image = "gpt-image" in model_id.lower()
        images_url = base_url + "/images/generations"

        valid_gpt_sizes = {"1024x1024", "1024x1536", "1536x1024", "auto"}
        valid_dalle3_sizes = {"1024x1024", "1024x1792", "1792x1024"}
        if is_gpt_image and size not in valid_gpt_sizes:
            size = "1024x1024"
        elif not is_gpt_image and size not in valid_dalle3_sizes:
            size = "1024x1024"

        payload = {"model": model_id, "prompt": prompt, "n": 1, "size": size}
        if is_gpt_image:
            payload["quality"] = quality if quality in ("low", "medium", "high", "auto") else "medium"

        async with httpx.AsyncClient(timeout=httpx.Timeout(connect=30.0, read=300.0, write=30.0, pool=30.0)) as client:
            resp = await client.post(images_url, json=payload, headers=headers)

            if resp.status_code != 200:
                error_text = resp.text[:500]
                try:
                    err_json = resp.json()
                    error_text = err_json.get("error", {}).get("message", error_text) if isinstance(err_json.get("error"), dict) else str(err_json.get("error", error_text))
                except Exception:
                    pass
                return [TextContent(type="text", text=f"Error: Image generation failed ({resp.status_code}): {error_text}")]

            data = resp.json()
            images = data.get("data", [])
            if not images:
                return [TextContent(type="text", text="Error: No images returned from API")]

            img = images[0]
            image_url = None
            # Prefix the instance's public base URL (existing app_public_url setting) so the
            # link is fully-qualified and clickable when the model echoes it. Empty = relative
            # same-origin path (unchanged default).
            _pub_base = (get_setting("app_public_url", "") or "").rstrip("/")

            if img.get("b64_json"):
                img_dir = Path(GENERATED_IMAGES_DIR)
                img_dir.mkdir(parents=True, exist_ok=True)
                filename = f"{uuid.uuid4().hex[:12]}.png"
                img_path = img_dir / filename
                img_path.write_bytes(base64.b64decode(img["b64_json"]))
                image_url = f"{_pub_base}/api/generated-image/{filename}"

                # Save to gallery
                try:
                    from src.database import SessionLocal, GalleryImage
                    db = SessionLocal()
                    db.add(GalleryImage(
                        id=str(uuid.uuid4()),
                        filename=filename,
                        prompt=prompt,
                        model=model_id,
                        size=size,
                        quality=payload.get("quality", "medium"),
                    ))
                    db.commit()
                    db.close()
                except Exception:
                    pass

            elif img.get("url"):
                image_url = img["url"]
            else:
                return [TextContent(type="text", text="Error: Unexpected image API response format")]

            # "Direct link:" rather than an "image_url:" label — small models copied the
            # label token ("image_url") into the link href, producing a broken link.
            result = (
                f"Generated image for: {prompt[:100]}\n"
                f"Direct link: {image_url}\n"
                f"model: {model_id}\nsize: {size}"
            )
            return [TextContent(type="text", text=result)]

    except httpx.TimeoutException:
        return [TextContent(type="text", text="Error: Image generation timed out (300s)")]
    except ValueError as e:
        return [TextContent(type="text", text=f"Error: {e}")]
    except Exception as e:
        return [TextContent(type="text", text=f"Error: {e}")]


async def run():
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(run())
