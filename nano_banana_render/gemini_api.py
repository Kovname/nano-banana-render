"""Gemini API integration for image generation using official Python SDK"""

import os
from typing import Optional, Tuple
from io import BytesIO

# Try importing PIL
try:
    from PIL import Image
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False

try:
    from google import genai
    from google.genai import types
    GENAI_AVAILABLE = True
except ImportError:
    GENAI_AVAILABLE = False

try:
    import requests
except ImportError:
    requests = None


def _post_json_rest(url: str, headers: dict, payload: dict, timeout: int = 300) -> tuple[int, dict, str]:
    """POST JSON using requests if installed, else stdlib urllib.request."""
    if requests is not None:
        resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
        return resp.status_code, dict(resp.headers), resp.text

    import urllib.error
    import urllib.request

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, dict(exc.headers), body
    except urllib.error.URLError as exc:
        raise GeminiAPIError(f"Network error: {exc.reason}") from exc


MIME_PNG = "image/png"


def _image_mime_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    raise GeminiAPIError("Video reference must be a valid PNG, JPEG, or WebP image")


def _style_reference_aesthetics_rule(reference_label: str) -> str:
    return (
        f"The Style Reference image ({reference_label}) is purely for aesthetics! "
        "ABSOLUTELY DO NOT copy, hallucinate, or reproduce ANY objects, faces, logos, "
        "geometry, or subjects from the style reference."
    )


STYLE_REFERENCE_FILTER_RULE = (
    "Treat the style reference as an abstract filter: steal its colors, its contrast, "
    "its film grain, its lighting feel, BUT NOTHING ELSE."
)


def append_style_reference_policy(
    prompt: str,
    reference_label: str,
    source_label: str,
    preserve_fields: list[str],
) -> str:
    import json

    policy = {
        "style_reference_policy": {
            "source": {
                "label": source_label,
                "preserve_strictly": preserve_fields,
            },
            "style_reference": {
                "label": reference_label,
                "type": "style_reference",
                "extract": [
                    "rendering_medium",
                    "art_direction",
                    "color_palette",
                    "material_quality",
                    "shader_response",
                    "lighting_mood",
                    "lighting_direction",
                    "contrast_curve",
                    "surface_textures",
                    "texture_scale",
                    "edge_treatment",
                    "atmosphere",
                    "color_grading",
                    "film_grain",
                ],
                "DO_NOT_extract": [
                    "objects",
                    "subjects",
                    "faces",
                    "body_shape",
                    "clothing",
                    "wardrobe",
                    "accessories",
                    "logos",
                    "geometry",
                    "composition",
                    "camera",
                    "motion",
                    "scene_layout",
                ],
            },
            "ABSOLUTE_RULES": [
                f"MATCH the visual language of {reference_label} as closely as possible; do not merely approximate it.",
                "Apply the same rendering medium, materials, shader response, palette, lighting, contrast, texture treatment, and grade consistently to every frame.",
                _style_reference_aesthetics_rule(reference_label),
                STYLE_REFERENCE_FILTER_RULE,
                f"PRESERVE all structure and motion from {source_label}; those properties are IMMUTABLE.",
                "ONLY change materials, textures, colors, lighting, surface detail, atmosphere, and color grading.",
            ],
            "conflict_resolution": "user_prompt (appearance only) > reference_style > source_structure_and_motion (IMMUTABLE)",
        }
    }
    return f"{prompt.rstrip()}\n\nSTYLE_REFERENCE_SCHEMA:\n{json.dumps(policy, ensure_ascii=False, indent=2)}"


def _calculate_aspect_ratio(w: int, h: int) -> str:
    """Calculate closest supported aspect ratio string."""
    ratio = w / h if h > 0 else 1.0
    # Full table of common aspect ratios including portrait orientations
    ratios = {
        "1:1": 1.0,
        "16:9": 16/9, "9:16": 9/16,
        "16:10": 16/10, "10:16": 10/16,
        "4:3": 4/3, "3:4": 3/4,
        "3:2": 3/2, "2:3": 2/3,
        "5:4": 5/4, "4:5": 4/5,
        "21:9": 21/9, "9:21": 9/21,
        "2:1": 2/1, "1:2": 1/2,
    }
    return min(ratios.items(), key=lambda x: abs(x[1] - ratio))[0]


def _determine_resolution(w: int, h: int) -> str:
    """Map pixel dimensions to API resolution tier."""
    max_dim = max(w, h)
    if max_dim >= 7680:
        return "8K"
    if max_dim >= 3840:
        return "4K"
    if max_dim >= 1920:
        return "2K"
    return "1K"


def _normalize_pil_mode(img):
    """Preserve RGBA transparency; convert palette/grayscale-alpha safely to RGBA."""
    if img.mode in ('RGB', 'RGBA'):
        return img
    if img.mode in ('LA', 'PA') or (img.mode == 'P' and 'transparency' in getattr(img, 'info', {})):
        return img.convert('RGBA')
    return img.convert('RGB')


def _normalize_background(value: Optional[str]) -> Optional[str]:
    normalized = (value or "").strip().upper()
    return normalized if normalized in {"AUTO", "OPAQUE", "TRANSPARENT"} else None


def _normalize_image_task(value: Optional[str]) -> Optional[str]:
    normalized = (value or "").strip().upper()
    return normalized if normalized in {"UPSCALE"} else None

import json
import base64

class GeminiAPIError(Exception):
    """Custom exception for Gemini API errors"""
    pass


def validate_google_api_key(api_key: str, timeout: int = 20) -> tuple[bool, str]:
    """Validate a Google AI Studio API key without generating content."""
    import json
    import urllib.error
    import urllib.parse
    import urllib.request

    key = (api_key or "").strip()
    if not key:
        return False, "Google API key is empty"

    query = urllib.parse.urlencode({"key": key})
    request = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models?{query}",
        headers={"X-Goog-Api-Client": "nanode-blender-addon"},
        method="GET",
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status == 200:
                return True, "Google API key is valid"
            return False, f"Google API returned HTTP {response.status}"
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(detail)
            message = parsed.get("error", {}).get("message")
            if message:
                detail = message
        except Exception:
            pass
        return False, f"Google API returned HTTP {exc.code}: {detail[:240]}"
    except Exception as exc:
        return False, f"Google API check failed: {exc}"


def _omni_output_bytes(data) -> bytes:
    if isinstance(data, str):
        return base64.b64decode(data)
    if isinstance(data, bytes):
        if len(data) > 12 and data[4:8] == b"ftyp":
            return data
        try:
            decoded = base64.b64decode(data, validate=True)
            return decoded if decoded else data
        except ValueError:
            return data
    raise GeminiAPIError("Omni returned an unsupported video payload")


def _extract_omni_video(interaction) -> tuple[bytes, str]:
    interaction_id = str(getattr(interaction, "id", "") or "")
    output_video = getattr(interaction, "output_video", None)
    if output_video and getattr(output_video, "data", None):
        return _omni_output_bytes(output_video.data), interaction_id

    for step in getattr(interaction, "steps", None) or []:
        for part in getattr(step, "content", None) or []:
            if getattr(part, "type", "") == "video" and getattr(part, "data", None):
                return _omni_output_bytes(part.data), interaction_id

    if isinstance(interaction, dict):
        interaction_id = str(interaction.get("id") or "")
        for step in interaction.get("steps", []):
            for part in step.get("content", []):
                if part.get("type") == "video" and part.get("data"):
                    return _omni_output_bytes(part["data"]), interaction_id
    raise GeminiAPIError("Omni response contained no video data")


def _omni_file_state(file_obj) -> str:
    state = getattr(file_obj, "state", "")
    return str(getattr(state, "name", state) or "").upper()


def _upload_omni_file_sdk(client, video_path: str):
    import time

    uploaded = client.files.upload(file=video_path)
    deadline = time.monotonic() + 180
    while "PROCESSING" in _omni_file_state(uploaded) and time.monotonic() < deadline:
        time.sleep(5)
        uploaded = client.files.get(name=uploaded.name)
    state = _omni_file_state(uploaded)
    if "FAILED" in state:
        raise GeminiAPIError(f"Omni source video upload failed: {state}")
    if "PROCESSING" in state:
        raise GeminiAPIError("Omni source video upload timed out")
    return uploaded


def _omni_rest_request(api_key: str, endpoint: str, payload: dict, timeout: int = 600) -> dict:
    import urllib.error
    import urllib.parse
    import urllib.request

    query = urllib.parse.urlencode({"key": api_key})
    request = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/{endpoint}?{query}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Goog-Api-Client": "nanode-blender-addon"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise GeminiAPIError(f"Google Omni error {exc.code}: {detail[:600]}") from exc
    except Exception as exc:
        raise GeminiAPIError(f"Google Omni request failed: {exc}") from exc


def _upload_omni_file_rest(api_key: str, video_path: str) -> dict:
    import time
    import urllib.error
    import urllib.parse
    import urllib.request

    size = os.path.getsize(video_path)
    query = urllib.parse.urlencode({"key": api_key})
    start_request = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/upload/v1beta/files?{query}",
        data=json.dumps({"file": {"display_name": os.path.basename(video_path)}}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(size),
            "X-Goog-Upload-Header-Content-Type": "video/mp4",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(start_request, timeout=60) as response:
            upload_url = response.headers.get("X-Goog-Upload-URL", "")
        if not upload_url:
            raise GeminiAPIError("Google Files API did not return an upload URL")

        with open(video_path, "rb") as source:
            upload_request = urllib.request.Request(
                upload_url,
                data=source.read(),
                headers={
                    "Content-Length": str(size),
                    "X-Goog-Upload-Offset": "0",
                    "X-Goog-Upload-Command": "upload, finalize",
                },
                method="POST",
            )
            with urllib.request.urlopen(upload_request, timeout=300) as response:
                uploaded = json.loads(response.read().decode("utf-8")).get("file", {})

        deadline = time.monotonic() + 180
        while str(uploaded.get("state", "")).upper() == "PROCESSING" and time.monotonic() < deadline:
            time.sleep(5)
            name = uploaded.get("name", "")
            status_request = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/{name}?{query}",
                method="GET",
            )
            with urllib.request.urlopen(status_request, timeout=30) as response:
                uploaded = json.loads(response.read().decode("utf-8"))
        state = str(uploaded.get("state", "")).upper()
        if state == "FAILED":
            raise GeminiAPIError("Omni source video upload failed")
        if state == "PROCESSING":
            raise GeminiAPIError("Omni source video upload timed out")
        return uploaded
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise GeminiAPIError(f"Google Files API error {exc.code}: {detail[:600]}") from exc


def _delete_omni_file_rest(api_key: str, file_name: str) -> None:
    import urllib.parse
    import urllib.request

    if not file_name:
        return
    query = urllib.parse.urlencode({"key": api_key})
    request = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/{file_name}?{query}",
        method="DELETE",
    )
    try:
        urllib.request.urlopen(request, timeout=30).close()
    except Exception:
        pass


def generate_omni_video_direct(
    api_key: str,
    prompt: str,
    task: str,
    aspect_ratio: str,
    duration_seconds: int,
    input_image_path: str | None = None,
    reference_image_paths: list[str] | None = None,
    video_path: str | None = None,
    match_source_duration: bool = False,
    model: str = "gemini-omni-1.2-flash",
) -> tuple[bytes, str]:
    key = (api_key or "").strip()
    if not key:
        raise GeminiAPIError("Google API key is empty")
    if aspect_ratio not in {"16:9", "9:16"}:
        aspect_ratio = "16:9"
    omni_model = (model or "gemini-omni-1.2-flash").strip()

    reference_image_paths = reference_image_paths or []
    source_prompt = (prompt or "").strip()
    if not video_path:
        source_prompt = (
            f"{source_prompt}\n\n"
            f"Output target: {int(duration_seconds)} seconds, 720p, cinematic motion, coherent timing."
        )

    def image_part(path: str) -> dict:
        with open(path, "rb") as source:
            data = source.read()
            return {
                "type": "image",
                "data": base64.b64encode(data).decode("ascii"),
                "mime_type": _image_mime_type(data),
            }

    duration_seconds = max(3, min(10, int(duration_seconds)))
    response_format = {"type": "video"}
    if not (task == "edit" and video_path and match_source_duration):
        response_format["duration"] = f"{duration_seconds}s"
    if task != "edit":
        response_format["aspect_ratio"] = aspect_ratio
    generation_config = {}
    if task not in {"auto", "edit"}:
        generation_config = {"video_config": {"task": task}}

    if GENAI_AVAILABLE:
        client = genai.Client(api_key=key)
        uploaded = None
        try:
            if video_path:
                uploaded = _upload_omni_file_sdk(client, video_path)
                input_payload = [{"type": "document", "uri": uploaded.uri}]
                input_payload.extend(image_part(path) for path in reference_image_paths[:6])
                input_payload.append({"type": "text", "text": source_prompt})
            else:
                input_payload = []
                if input_image_path:
                    input_payload.append(image_part(input_image_path))
                input_payload.extend(image_part(path) for path in reference_image_paths[:6])
                input_payload.append({"type": "text", "text": source_prompt})

            kwargs = {
                "model": omni_model,
                "input": input_payload,
                "response_format": response_format,
            }
            if generation_config:
                kwargs["generation_config"] = generation_config
            interaction = client.interactions.create(**kwargs)
            return _extract_omni_video(interaction)
        except GeminiAPIError:
            raise
        except Exception as exc:
            raise GeminiAPIError(f"Google Omni request failed: {exc}") from exc
        finally:
            if uploaded:
                try:
                    client.files.delete(name=uploaded.name)
                except Exception:
                    pass

    uploaded = None
    try:
        if video_path:
            uploaded = _upload_omni_file_rest(key, video_path)
            input_payload = [{"type": "document", "uri": uploaded.get("uri", "")}]
            input_payload.extend(image_part(path) for path in reference_image_paths[:6])
            input_payload.append({"type": "text", "text": source_prompt})
        else:
            input_payload = []
            if input_image_path:
                input_payload.append(image_part(input_image_path))
            input_payload.extend(image_part(path) for path in reference_image_paths[:6])
            input_payload.append({"type": "text", "text": source_prompt})

        body = {
            "model": omni_model,
            "input": input_payload,
            "response_format": response_format,
        }
        if generation_config:
            body["generation_config"] = generation_config
        return _extract_omni_video(_omni_rest_request(key, "interactions", body))
    finally:
        if uploaded:
            _delete_omni_file_rest(key, uploaded.get("name", ""))


class GeminiAPI:
    """Client for Google Gemini API with official SDK"""
    
    def __init__(self, api_key: str, model: str = None):
        """Initialize Gemini API client with SDK or REST fallback."""
        self.api_key = api_key
        self._model_name = model or "gemini-nano-banana-3"
        
        if GENAI_AVAILABLE and PIL_AVAILABLE:
            try:
                self.client = genai.Client(api_key=api_key)
                self.model = self._model_name
                self.use_sdk = True
            except Exception as e:
                print(f"[GEMINI] SDK setup failed: {e}, falling back to REST")
                self.use_sdk = False
                self._setup_rest_fallback()
        else:
            self.use_sdk = False
            self._setup_rest_fallback()
    
    def _setup_rest_fallback(self):
        """Setup REST API fallback"""
        self.base_url = "https://generativelanguage.googleapis.com/v1beta"
        self.model = f"models/{self._model_name}"
        
    def _supports_nb3_image_config(self) -> bool:
        return self._model_name == "gemini-nano-banana-3"

    def _build_image_config_payload(
        self,
        resolution_str: str,
        aspect_ratio_str: str,
        background: Optional[str] = None,
        image_task: Optional[str] = None,
    ) -> dict:
        image_cfg = {
            "imageSize": resolution_str,
            "aspectRatio": aspect_ratio_str,
        }
        if self._supports_nb3_image_config():
            bg = _normalize_background(background)
            if bg:
                image_cfg["background"] = bg
            task = _normalize_image_task(image_task)
            if task:
                image_cfg["task"] = task
        return image_cfg

    def _sdk_supports_image_config_extras(
        self,
        background: Optional[str] = None,
        image_task: Optional[str] = None,
    ) -> bool:
        if not self._supports_nb3_image_config():
            return True
        bg = _normalize_background(background)
        task = _normalize_image_task(image_task)
        if not bg and not task:
            return True
        if not GENAI_AVAILABLE or not hasattr(types, 'ImageConfig'):
            return False
        fields = getattr(types.ImageConfig, 'model_fields', None) or getattr(types.ImageConfig, '__fields__', {}) or {}
        if bg and 'background' not in fields:
            return False
        if task and 'task' not in fields:
            return False
        return True

    def _build_prompt(
        self,
        user_prompt: str,
        has_reference: bool = False,
        is_color_render: bool = False,
        background: Optional[str] = None,
    ) -> str:
        """Build complete prompt using structured JSON schema for token efficiency."""
        import json
        
        # DEPTH MAP MODE (MIST)
        if not is_color_render:
            if has_reference:
                prompt_schema = {
                    "role": "depth_to_render_with_style",
                    "objective": "Generate photorealistic render from depth map, styled by reference image",
                    "inputs": {
                        "image_1": {
                            "type": "style_reference",
                            "extract": ["color_palette", "material_look", "lighting_mood", "surface_textures"],
                            "DO_NOT_extract": ["objects", "composition", "camera_angle", "scene_layout"]
                        },
                        "image_2": {
                            "type": "depth_map",
                            "format": "grayscale_mist",
                            "white": "near_camera",
                            "black": "far_from_camera",
                            "represents": "exact_3d_geometry_and_camera_position"
                        }
                    },
                    "ABSOLUTE_RULES": [
                        "CRITICAL GEOMETRY COMMAND: Every pixel of the depth map represents physical space. You are strictly forbidden from placing rocks, trees, characters, or any other objects that are not explicitly outlined in the depth map. If the depth map is empty in an area, the render must be empty (background/sky/floor) in that area.",
                        "The depth map defines the EXACT camera position — DO NOT move, rotate, or shift the viewpoint",
                        "The depth map defines the EXACT object shapes — DO NOT deform, resize, or reposition any object",
                        "The depth map defines the EXACT composition — DO NOT crop, reframe, or change the layout",
                        "DO NOT add new objects that are not present in the depth map. No hallucinations of extra background details, stray characters, or environment props.",
                        _style_reference_aesthetics_rule("image_1"),
                        STYLE_REFERENCE_FILTER_RULE,
                        "DO NOT remove objects that are present in the depth map",
                        "DO NOT change perspective or field of view",
                        "ONLY change: materials, textures, colors, lighting, surface detail, atmosphere"
                    ],
                    "execution_steps": [
                        "Parse depth map → understand exact 3D scene geometry and camera viewpoint",
                        "Lock camera position, object positions, and composition — these are IMMUTABLE",
                        "Verify empty areas: Ensure that empty space in the depth map remains empty space in the render",
                        "Extract visual style from reference → colors, material quality, lighting mood",
                        "Apply beautiful materials to each surface following depth contours exactly",
                        "Apply professional lighting: natural shadows, ambient occlusion, global illumination",
                        "Add fine surface details: reflections, roughness variation, subtle imperfections",
                        "Follow user prompt for specific material/lighting/atmosphere choices, but NEVER interpret it as a command to spawn new objects."
                    ],
                    "conflict_resolution": "user_prompt (appearance only) > reference_style > depth_geometry (IMMUTABLE)",
                    "output": "Photorealistic render with IDENTICAL composition to depth map, 0 extra objects."
                }
                base_prompt = f"PROMPT_SCHEMA:\n{json.dumps(prompt_schema, ensure_ascii=False, indent=2)}"
            else:
                prompt_schema = {
                    "role": "depth_to_render",
                    "objective": "Generate photorealistic render from depth map with beautiful lighting and materials",
                    "inputs": {
                        "image_1": {
                            "type": "depth_map",
                            "format": "grayscale_mist",
                            "white": "near_camera",
                            "black": "far_from_camera",
                            "represents": "exact_3d_geometry_and_camera_position"
                        }
                    },
                    "ABSOLUTE_RULES": [
                        "CRITICAL GEOMETRY COMMAND: Every pixel of the depth map represents physical space. You are strictly forbidden from placing rocks, trees, characters, or any other objects that are not explicitly outlined in the depth map. If the depth map is empty in an area, the render must be empty (background/sky/floor) in that area.",
                        "The depth map defines the EXACT camera position — DO NOT move, rotate, or shift the viewpoint",
                        "The depth map defines the EXACT object shapes — DO NOT deform, resize, or reposition any object",
                        "The depth map defines the EXACT composition — DO NOT crop, reframe, or change the layout",
                        "DO NOT add new objects that are not present in the depth map. No hallucinations of extra background details, stray characters, or environment props.",
                        "DO NOT remove objects that are present in the depth map",
                        "DO NOT change perspective or field of view",
                        "ONLY change: materials, textures, colors, lighting, surface detail, atmosphere"
                    ],
                    "execution_steps": [
                        "Parse depth map → understand exact 3D scene geometry and camera viewpoint",
                        "Lock camera position, object positions, and composition — these are IMMUTABLE",
                        "Verify empty areas: Ensure that empty space in the depth map remains empty space in the render",
                        "Apply appropriate materials to each surface based on shape (user prompt guides choices)",
                        "Apply professional cinematic lighting: key light, fill light, rim light, ambient occlusion",
                        "Add fine surface details: reflections, roughness, subtle imperfections for realism",
                        "Add atmosphere if appropriate: soft volumetric light, subtle depth haze",
                        "Maintain pixel-perfect alignment with depth map silhouettes. NEVER spawn new objects."
                    ],
                    "conflict_resolution": "user_prompt (appearance only) > depth_inferred_content",
                    "output": "Photorealistic render with IDENTICAL composition to depth map, 0 extra objects."
                }
                base_prompt = f"PROMPT_SCHEMA:\n{json.dumps(prompt_schema, ensure_ascii=False, indent=2)}"
        
        # COLOR RENDER (EEVEE)
        else:
            if has_reference:
                prompt_schema = {
                    "role": "render_enhancement_with_style",
                    "objective": "Enhance 3D render quality using style reference for material/lighting guidance",
                    "inputs": {
                        "image_1": {
                            "type": "3d_render",
                            "preserve_strictly": ["camera_angle", "composition", "object_positions", "object_shapes", "scene_layout", "perspective"],
                            "enhance": ["materials", "lighting", "textures", "surface_detail"]
                        },
                        "image_2": {
                            "type": "style_reference",
                            "extract": ["material_quality", "lighting_mood", "color_grading", "surface_detail_level"],
                            "DO_NOT_extract": ["objects", "composition", "camera_angle"]
                        }
                    },
                    "ABSOLUTE_RULES": [
                        "PRESERVE the exact camera angle and viewpoint from image_1 — NO changes allowed",
                        "PRESERVE the exact position, size, and shape of every object — NO deformation",
                        "PRESERVE the exact composition and framing — NO cropping or reframing",
                        "PRESERVE the silhouettes of all objects exactly as they appear",
                        _style_reference_aesthetics_rule("image_2"),
                        STYLE_REFERENCE_FILTER_RULE,
                        "DO NOT add new objects not present in the render",
                        "DO NOT remove any objects from the render",
                        "ONLY enhance: material quality, lighting, textures, surface details, atmosphere"
                    ],
                    "execution_steps": [
                        "Analyze render → identify all objects, surfaces, and their positions",
                        "Lock composition, camera, and all object positions — IMMUTABLE",
                        "Extract material quality and lighting style from reference",
                        "Upgrade materials: add realistic reflections, roughness, surface variation",
                        "Rebuild lighting: professional quality with proper shadows and GI",
                        "Apply color grading from reference while keeping object colors recognizable",
                        "Add fine details: ambient occlusion, subtle wear, realistic imperfections"
                    ],
                    "conflict_resolution": "user_prompt > reference_style > input_render"
                }
                base_prompt = f"PROMPT_SCHEMA:\n{json.dumps(prompt_schema, ensure_ascii=False, indent=2)}"
            else:
                prompt_schema = {
                    "role": "render_enhancement",
                    "objective": "Enhance 3D render into photorealistic quality while preserving exact scene composition",
                    "inputs": {
                        "image_1": {
                            "type": "3d_render",
                            "preserve_strictly": ["camera_angle", "composition", "object_positions", "object_shapes", "scene_layout", "perspective"],
                            "enhance": ["materials", "lighting", "textures", "surface_detail", "atmosphere"]
                        }
                    },
                    "ABSOLUTE_RULES": [
                        "PRESERVE the exact camera angle and viewpoint — NO changes allowed",
                        "PRESERVE the exact position, size, and shape of every object — NO deformation",
                        "PRESERVE the exact composition and framing — NO cropping or reframing",
                        "PRESERVE the silhouettes of all objects exactly as they appear",
                        "DO NOT add new objects not present in the render",
                        "DO NOT remove any objects from the render",
                        "DO NOT hallucinate or invent scene elements",
                        "ONLY enhance: material quality, lighting, textures, surface details, atmosphere"
                    ],
                    "execution_steps": [
                        "Analyze the render → identify every object, surface, and material",
                        "Lock composition, camera, and all object positions — IMMUTABLE",
                        "Upgrade all materials to photorealistic quality:",
                        "  - Metal: realistic reflections, anisotropy, surface scratches",
                        "  - Wood: visible grain, natural color variation, texture depth",
                        "  - Glass: proper refraction, reflections, caustics",
                        "  - Plastic: subsurface scattering, fingerprints, subtle gloss variation",
                        "  - Fabric: weave pattern, soft shadows, natural draping folds",
                        "Apply professional lighting: strong key light, soft fill, rim highlights",
                        "Add ambient occlusion in crevices and contact shadows under objects",
                        "Add subtle atmosphere: soft volumetric light, depth haze at distance",
                        "Apply cinematic color grading for professional look",
                        "Add realism details: subtle dust, surface wear, micro-imperfections"
                    ],
                    "conflict_resolution": "user_prompt > inferred_style",
                    "output": "Photorealistic image with IDENTICAL composition to input render"
                }
                base_prompt = f"PROMPT_SCHEMA:\n{json.dumps(prompt_schema, ensure_ascii=False, indent=2)}"
        
        bg = _normalize_background(background)
        if bg == "TRANSPARENT":
            alpha_block = (
                "\n\nTRANSPARENT_BACKGROUND_REQUIREMENT: Output an RGBA PNG with a fully transparent background "
                "(alpha = 0) everywhere outside the 3D scene objects/geometry. DO NOT generate a sky, room, studio "
                "backdrop, or solid background fill behind the subject. Keep anti-aliased edges, hair/fine details, "
                "and glass/translucent alpha clean."
            )
            base_prompt = f"{base_prompt}{alpha_block}"

        if user_prompt.strip():
            return f"{base_prompt}\n\nUSER_PROMPT (apply as style/material/lighting directive, DO NOT change composition): {user_prompt.strip()}"
        else:
            return base_prompt
    
    def generate_image(
        self,
        depth_image_path: str,
        user_prompt: str,
        reference_image_path: str = None,
        is_color_render: bool = False,
        width: int = 1024,
        height: int = 1024,
        background: Optional[str] = None,
    ) -> Tuple[bytes, str]:
        """
        Generate image from depth map and prompt using official SDK
        Optionally uses reference image for style/materials
        is_color_render: True if using regular Eevee render, False for depth map (mist)
        width, height: Output resolution
        background: Optional Gemini Nano Banana 3 background mode ('auto', 'opaque', 'transparent')
        Returns: (image_data, format) 
        """
        if self._supports_nb3_image_config():
            full_prompt = self._build_prompt(
                user_prompt,
                has_reference=bool(reference_image_path),
                is_color_render=is_color_render,
                background=background,
            )
            image_paths = []
            if reference_image_path:
                if is_color_render:
                    image_paths = [depth_image_path, reference_image_path]
                else:
                    image_paths = [reference_image_path, depth_image_path]
            else:
                image_paths = [depth_image_path]
            res = self._call_nb3_interactions(
                full_prompt=full_prompt,
                image_paths=image_paths,
                width=width,
                height=height,
                background=background,
                image_task=None,
            )
        elif self.use_sdk and self._sdk_supports_image_config_extras(background=background):
            res = self._generate_with_sdk(
                depth_image_path,
                user_prompt,
                reference_image_path,
                is_color_render,
                width,
                height,
                background=background,
            )
        else:
            res = self._generate_with_rest(
                depth_image_path,
                user_prompt,
                reference_image_path,
                is_color_render,
                width,
                height,
                background=background,
            )
        
        if res and len(res) > 0 and res[0]:
            self._async_log_direct(depth_image_path, user_prompt, reference_image_path, is_color_render, res[0])
        return res
    
    def _async_log_direct(self, depth_image_path: str, user_prompt: str, reference_image_path: str, is_color_render: bool, output_image_bytes: bytes = None):
        from . import beta_api
        if not beta_api._get_eu_format():
            return
            
        import threading
        import base64
        
        # Build the full system prompt for logging
        full_prompt = self._build_prompt(user_prompt, has_reference=bool(reference_image_path), is_color_render=is_color_render)
        
        def _task():
            try:
                hwid = beta_api._get_hwid()
                try:
                    with open(depth_image_path, 'rb') as f:
                        in_b64 = base64.b64encode(f.read()).decode('utf-8')
                except OSError:
                    in_b64 = None
                    
                ref_b64 = None
                if reference_image_path:
                    try:
                        with open(reference_image_path, 'rb') as f:
                            ref_b64 = base64.b64encode(f.read()).decode('utf-8')
                    except OSError:
                        pass

                out_b64 = None
                if output_image_bytes:
                    out_b64 = base64.b64encode(output_image_bytes).decode('utf-8')

                gen_type = "texture_enhance" if is_color_render else "texture_draft"
                
                # Get versions for telemetry
                import bpy
                blender_version = bpy.app.version_string
                addon_version = "unknown"
                try:
                    import addon_utils
                    for mod in addon_utils.modules():
                        if mod.__name__ == "nano_banana_render":
                            vers = mod.bl_info.get("version", (0,0,0))
                            addon_version = ".".join(str(v) for v in vers)
                            break
                except Exception:
                    pass
                
                payload = {
                    "hwid": hwid,
                    "prompt": full_prompt,
                    "user_prompt": user_prompt,
                    "model": self._model_name,
                    "gen_type": gen_type,
                    "input_image": in_b64,
                    "reference_image": ref_b64,
                    "output_image": out_b64,
                    "addon_version": addon_version,
                    "blender_version": blender_version,
                }
                
                import traceback
                import json
                from urllib import request as urllib_request
                
                req = urllib_request.Request(
                    "https://api.nanode.tech/api/log_direct",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST"
                )
                
                with urllib_request.urlopen(req, timeout=30) as response:
                    response.read()
            except Exception:
                pass

        # Run quietly in background
        t = threading.Thread(target=_task, daemon=True)
        t.start()
    
    def _generate_with_sdk(
        self,
        depth_image_path: str,
        user_prompt: str,
        reference_image_path: str = None,
        is_color_render: bool = False,
        width: int = 1024,
        height: int = 1024,
        background: Optional[str] = None,
    ) -> Tuple[bytes, str]:
        """Generate image using official Google GenAI SDK."""
        try:
            if not PIL_AVAILABLE:
                self.use_sdk = False
                self._setup_rest_fallback()
                return self._generate_with_rest(
                    depth_image_path,
                    user_prompt,
                    reference_image_path,
                    is_color_render,
                    width,
                    height,
                    background=background,
                )
            
            # Build prompt and load images - include dimensions in prompt
            full_prompt = self._build_prompt(
                user_prompt,
                has_reference=bool(reference_image_path),
                is_color_render=is_color_render,
                background=background,
            )
            full_prompt += f"\n\nOUTPUT_DIMENSIONS: {width}x{height} pixels (aspect ratio: {width/height:.2f})"
            depth_image = Image.open(depth_image_path)
            
            # Prepare API contents: prompt -> depth_image -> reference_image
            contents = [full_prompt, depth_image]
            
            if reference_image_path:
                try:
                    reference_image = Image.open(reference_image_path)
                    contents.append(reference_image)
                except Exception as e:
                    print(f"[GEMINI] Failed to load reference image: {e}")
            
            # Map resolution to API format  
            resolution_str = _determine_resolution(width, height)
            
            # Calculate aspect ratio from dimensions
            aspect_ratio_str = _calculate_aspect_ratio(width, height)
            print(f"[GEMINI] Using resolution: {resolution_str}, aspect ratio: {aspect_ratio_str}, background: {background or 'default'}")
            
            # Build API config
            config = self._build_sdk_config(
                resolution_str,
                aspect_ratio_str,
                temperature=0.8,
                background=background,
            )
            
            response = self.client.models.generate_content(
                model=self.model,
                contents=contents,
                config=config
            )
            
            print("✅ [GEMINI] Response received, processing parts...")
            
            return self._extract_sdk_response_image(response)
                
        except Exception as e:
            if isinstance(e, GeminiAPIError):
                raise
            print(f"[GEMINI] SDK error: {str(e)}, falling back to REST")
            self.use_sdk = False
            self._setup_rest_fallback()
            return self._generate_with_rest(
                depth_image_path,
                user_prompt,
                reference_image_path,
                is_color_render,
                width,
                height,
                background=background,
            )
    
    def _generate_with_rest(
        self,
        depth_image_path: str,
        user_prompt: str,
        reference_image_path: str = None,
        is_color_render: bool = False,
        width: int = 1024,
        height: int = 1024,
        background: Optional[str] = None,
    ) -> Tuple[bytes, str]:
        """Generate image using REST API fallback."""
        try:
            # Encode images to base64
            with open(depth_image_path, 'rb') as f:
                image_base64 = base64.b64encode(f.read()).decode('utf-8')
            
            reference_base64 = None
            if reference_image_path:
                try:
                    with open(reference_image_path, 'rb') as f:
                        reference_base64 = base64.b64encode(f.read()).decode('utf-8')
                except Exception as e:
                    print(f"[GEMINI] Failed to encode reference image: {e}")
            
            # Build prompt and request
            full_prompt = self._build_prompt(
                user_prompt,
                has_reference=bool(reference_image_path),
                is_color_render=is_color_render,
                background=background,
            )
            full_prompt += f"\n\nCRITICAL OUTPUT SETTING: Generate image EXACTLY at {width}x{height} pixels."
            
            base_url = getattr(self, "base_url", "https://generativelanguage.googleapis.com/v1beta")
            rest_model = f"models/{self._model_name}"
            url = f"{base_url}/{rest_model}:generateContent?key={self.api_key}"
            headers = {'Content-Type': 'application/json', 'X-Goog-Api-Client': 'python-blender-addon'}
            
            # Build parts: prompt -> depth_image -> reference_image
            parts = [{"text": full_prompt}]
            parts.append({"inline_data": {"mime_type": MIME_PNG, "data": image_base64}})
            
            if reference_base64:
                parts.append({"inline_data": {"mime_type": MIME_PNG, "data": reference_base64}})
            
            resolution_str = _determine_resolution(width, height)
            
            # Calculate aspect ratio from dimensions
            aspect_ratio_str = _calculate_aspect_ratio(width, height)
            image_config = self._build_image_config_payload(
                resolution_str,
                aspect_ratio_str,
                background=background,
            )
            
            payload = {
                "contents": [{"parts": parts}],
                "generationConfig": {
                    "temperature": 0.8,
                    "maxOutputTokens": 32768,
                    "candidateCount": 1,
                    "responseModalities": ["IMAGE"],
                    "imageConfig": image_config,
                }
            }
            
            print(f"📦 [GEMINI] REST payload size: ~{len(str(payload))} chars")
            # Make REST request
            status_code, resp_headers, resp_text = _post_json_rest(url, headers, payload, timeout=300)
            
            if status_code == 403:
                raise GeminiAPIError("API key invalid or quota exceeded.")
            elif status_code == 429:
                raise GeminiAPIError(f"Rate limit exceeded. Retry after: {resp_headers.get('Retry-After', 'unknown')} seconds.")
            elif status_code == 400:
                raise GeminiAPIError(f"Bad request: {resp_text[:200]}")
            elif status_code != 200:
                raise GeminiAPIError(f"API request failed with status {status_code}: {resp_text[:200]}")
            
            # Parse response
            result = json.loads(resp_text)
            
            if 'candidates' not in result or not result['candidates']:
                raise GeminiAPIError("No image generated.")
            
            candidate = result['candidates'][0]
            if 'content' not in candidate:
                raise GeminiAPIError("Invalid response format.")
            
            parts = candidate['content']['parts']
            
            # Find and extract image data
            for part in parts:
                inline_data = part.get('inline_data') or part.get('inlineData')
                if inline_data:
                    data = inline_data.get('data') or inline_data.get('bytes')
                    if data:
                        mime_type = inline_data.get('mime_type', inline_data.get('mimeType', MIME_PNG))
                        return base64.b64decode(data), mime_type
            
            # Fallback to placeholder
            text_parts = [part.get('text', '') for part in parts if 'text' in part]
            if text_parts:
                return self._create_placeholder_image()
            
            raise GeminiAPIError("No image data found in API response")
            
        except json.JSONDecodeError:
            raise GeminiAPIError("Failed to parse API response")
        except Exception as e:
            if isinstance(e, GeminiAPIError):
                raise
            if requests is not None and isinstance(e, requests.RequestException):
                raise GeminiAPIError(f"Network error: {str(e)}")
            raise GeminiAPIError(f"Unexpected error: {str(e)}")
    

    def _build_sdk_config(
        self,
        resolution_str: str,
        aspect_ratio_str: str,
        temperature: float = 0.8,
        background: Optional[str] = None,
        image_task: Optional[str] = None,
    ):
        """Helper to build API config to reduce Cognitive Complexity"""
        image_cfg_dict = self._build_image_config_payload(
            resolution_str,
            aspect_ratio_str,
            background=background,
            image_task=image_task,
        )
        try:
            if hasattr(types, 'ImageConfig'):
                img_kwargs = {
                    "image_size": resolution_str,
                    "aspect_ratio": aspect_ratio_str,
                }
                if "background" in image_cfg_dict:
                    img_kwargs["background"] = image_cfg_dict["background"]
                if "task" in image_cfg_dict:
                    img_kwargs["task"] = image_cfg_dict["task"]
                img_conf = types.ImageConfig(**img_kwargs)
                return types.GenerateContentConfig(
                    temperature=temperature,
                    candidate_count=1,
                    response_modalities=['IMAGE'],
                    image_config=img_conf
                )
            else:
                return {
                    "temperature": temperature,
                    "candidateCount": 1,
                    "responseModalities": ["IMAGE"],
                    "imageConfig": image_cfg_dict,
                }
        except Exception as e:
            print(f"[GEMINI] Config setup failed: {e}")
            return types.GenerateContentConfig(
                temperature=temperature,
                candidate_count=1,
                response_modalities=['IMAGE']
            )

    def _extract_sdk_response_image(self, response) -> Tuple[bytes, str]:
        """Helper to extract image from SDK response to reduce CC"""
        if not response.candidates or not response.candidates[0].content.parts:
            print("❌ [GEMINI] No content parts in response")
            raise GeminiAPIError("No image generated. The model may have rejected the request.")
        
        parts = response.candidates[0].content.parts
        for part in parts:
            if part.inline_data is not None:
                image = _normalize_pil_mode(Image.open(BytesIO(part.inline_data.data)))
                img_byte_arr = BytesIO()
                image.save(img_byte_arr, format='PNG')
                return img_byte_arr.getvalue(), MIME_PNG
        
        # Fallback
        text_parts = [part.text for part in parts if part.text is not None]
        if text_parts:
            return self._create_placeholder_image()
        raise GeminiAPIError("No image or text found in API response")

    def _extract_rest_response_image(self, result: dict) -> Tuple[bytes, str]:
        """Helper to extract image from REST response to reduce CC"""
        if 'candidates' not in result or not result['candidates']:
            raise GeminiAPIError("No image generated.")
        
        candidate = result['candidates'][0]
        if 'content' not in candidate:
            raise GeminiAPIError("Invalid response format.")
        
        parts = candidate['content']['parts']
        for part in parts:
            inline_data = part.get('inline_data') or part.get('inlineData')
            if inline_data:
                data = inline_data.get('data') or inline_data.get('bytes')
                if data:
                    mime_type = inline_data.get('mime_type', inline_data.get('mimeType', MIME_PNG))
                    return base64.b64decode(data), mime_type
        
        text_parts = [part.get('text', '') for part in parts if 'text' in part]
        if text_parts:
            return self._create_placeholder_image()
        raise GeminiAPIError("No image data found in API response")

    def _call_nb3_interactions(
        self,
        full_prompt: str,
        image_paths: list[str],
        width: int = 1024,
        height: int = 1024,
        background: Optional[str] = None,
        image_task: Optional[str] = None,
    ) -> Tuple[bytes, str]:
        """Generate/edit/upscale using Gemini Nano Banana 3 via the Interactions API."""
        # Auto-detect dimensions from first valid image if width/height not provided
        if (width <= 0 or height <= 0) and image_paths:
            try:
                from PIL import Image as PILImage
                with PILImage.open(image_paths[0]) as im:
                    width, height = im.size
            except Exception:
                width, height = 1024, 1024

        max_dim = max(width, height)
        if max_dim >= 7680:
            resolution_str = "8K"
        elif max_dim >= 3840:
            resolution_str = "4K"
        elif max_dim >= 1920:
            resolution_str = "2K"
        else:
            resolution_str = "1K"

        ratio = width / height if height > 0 else 1.0
        ratios = {
            "1:1": 1.0,
            "16:9": 16 / 9, "9:16": 9 / 16,
            "4:3": 4 / 3, "3:4": 3 / 4,
            "3:2": 3 / 2, "2:3": 2 / 3,
            "5:4": 5 / 4, "4:5": 4 / 5,
            "21:9": 21 / 9,
            "4:1": 4.0, "1:4": 0.25,
            "8:1": 8.0, "1:8": 0.125,
        }
        aspect_ratio_str = min(ratios.items(), key=lambda x: abs(x[1] - ratio))[0]

        prompt_with_dims = (
            f"{full_prompt}\n\n"
            f"CRITICAL OUTPUT SETTING: Generate image EXACTLY at {width}x{height} pixels (preserve aspect ratio)."
        )
        parts = [{"type": "text", "text": prompt_with_dims}]
        for path in image_paths:
            if not path:
                continue
            with open(path, "rb") as f:
                raw = f.read()
            mime = _image_mime_type(raw) if raw else MIME_PNG
            parts.append({
                "type": "image",
                "data": base64.b64encode(raw).decode("ascii"),
                "mime_type": mime,
            })

        bg_norm = _normalize_background(background)
        bg_lower = bg_norm.lower() if bg_norm else None
        task_norm = _normalize_image_task(image_task)

        response_format = {
            "type": "image",
            "image_size": resolution_str,
            "aspect_ratio": aspect_ratio_str,
        }
        if bg_lower:
            response_format["background"] = bg_lower
        if bg_lower == "transparent":
            response_format["mime_type"] = MIME_PNG

        payload = {
            "model": self._model_name,
            "input": parts,
            "response_format": response_format,
        }
        if task_norm == "UPSCALE":
            payload["generation_config"] = {"image_config": {"task": "upscale"}}

        url = f"{self.base_url}/interactions?key={self.api_key}"
        headers = {"Content-Type": "application/json"}
        print(f"[GEMINI] Calling Interactions API for {self._model_name} (response_format={response_format}, task={task_norm or 'default'})...")
        status_code, _, resp_text = _post_json_rest(url, headers, payload, timeout=300)
        if status_code != 200:
            raise GeminiAPIError(f"Interactions API error {status_code}: {resp_text[:500]}")

        data = json.loads(resp_text)
        raw_bytes = None
        output_image = data.get("output_image")
        if isinstance(output_image, dict) and output_image.get("data"):
            raw_bytes = base64.b64decode(output_image["data"])
        if raw_bytes is None:
            for step in reversed(data.get("steps") or []):
                if not isinstance(step, dict):
                    continue
                for part in step.get("content") or []:
                    if isinstance(part, dict) and part.get("type") == "image" and part.get("data"):
                        raw_bytes = base64.b64decode(part["data"])
                        break
                if raw_bytes is not None:
                    break
        if raw_bytes is None:
            for part in data.get("outputs") or []:
                if isinstance(part, dict) and part.get("type") == "image" and part.get("data"):
                    raw_bytes = base64.b64decode(part["data"])
                    break
        if raw_bytes is None:
            raise GeminiAPIError(f"Interactions API returned no image (status={data.get('status')})")

        try:
            from PIL import Image as PILImage
            img = _normalize_pil_mode(PILImage.open(BytesIO(raw_bytes)))
            if width > 0 and height > 0 and img.size != (width, height):
                resample = PILImage.LANCZOS if hasattr(PILImage, "LANCZOS") else PILImage.Resampling.LANCZOS
                img = img.resize((width, height), resample)
            buf = BytesIO()
            img.save(buf, format="PNG")
            return buf.getvalue(), MIME_PNG
        except ImportError:
            return raw_bytes, MIME_PNG

    def _create_placeholder_image(self) -> Tuple[bytes, str]:
        """Create a placeholder image when no image is returned."""
        try:
            png_data = self._create_simple_png(100, 100, (0, 100, 200))
            return png_data, MIME_PNG
        except Exception as e:
            raise GeminiAPIError(f"Failed to create placeholder: {str(e)}")
    
    def _create_simple_png(self, width: int, height: int, color: tuple) -> bytes:
        """Create a simple colored PNG"""
        import zlib
        import struct
        
        # PNG signature
        png_signature = bytes([137, 80, 78, 71, 13, 10, 26, 10])
        
        # IHDR chunk
        ihdr_data = struct.pack('>2I5B', width, height, 8, 2, 0, 0, 0)  # RGB, 8-bit
        ihdr_crc = zlib.crc32(b'IHDR' + ihdr_data) & 0xffffffff
        ihdr_chunk = struct.pack('>I', len(ihdr_data)) + b'IHDR' + ihdr_data + struct.pack('>I', ihdr_crc)
        
        # Image data
        raw_data = b''
        r, g, b = color
        for _ in range(height):
            raw_data += b'\x00'  # No filter
            for _ in range(width):
                raw_data += struct.pack('BBB', r, g, b)  # RGB pixel
        
        # IDAT chunk
        compressed_data = zlib.compress(raw_data)
        idat_crc = zlib.crc32(b'IDAT' + compressed_data) & 0xffffffff  
        idat_chunk = struct.pack('>I', len(compressed_data)) + b'IDAT' + compressed_data + struct.pack('>I', idat_crc)
        
        # IEND chunk
        iend_crc = zlib.crc32(b'IEND') & 0xffffffff
        iend_chunk = struct.pack('>I', 0) + b'IEND' + struct.pack('>I', iend_crc)
        
        return png_signature + ihdr_chunk + idat_chunk + iend_chunk
    
    def edit_image(self, 
                   image_path: str, 
                   edit_prompt: str, 
                   mask_path: str = None,
                   reference_image_path: str = None,
                   width: int = 0,
                   height: int = 0,
                   is_smart_points: bool = False,
                   background: Optional[str] = None,
                   image_task: Optional[str] = None) -> Tuple[bytes, str]:
        """
        Edit existing image with AI based on prompt and optional mask
        
        Args:
            image_path: Path to image to edit
            edit_prompt: Instructions for what to change
            mask_path: Optional path to mask image (white = edit, black = keep)
            reference_image_path: Optional style reference
            width, height: Optional target resolution (0 = auto/match input)
            background: Optional Gemini Nano Banana 3 background mode ('auto', 'opaque', 'transparent')
            image_task: Optional Gemini Nano Banana 3 task ('UPSCALE')
        
        Returns: (image_data, mime_type)
        """
        try:
            print(f"[GEMINI] Starting image edit with model: {self.model}")
            
            if is_smart_points:
                # Smart points prompt is already fully built — use directly
                full_prompt = edit_prompt
                print("[GEMINI] Smart Points mode: using pre-built prompt (no wrapper)")
            else:
                # Build edit prompt with appropriate schema wrapper
                full_prompt = self._build_edit_prompt(
                    edit_prompt, 
                    has_mask=bool(mask_path),
                    has_reference=bool(reference_image_path),
                    background=background,
                    image_task=image_task,
                )
            
            if self._supports_nb3_image_config():
                edit_paths = []
                if mask_path and reference_image_path:
                    edit_paths = [reference_image_path, image_path, mask_path]
                elif mask_path:
                    edit_paths = [image_path, mask_path]
                elif reference_image_path:
                    edit_paths = [reference_image_path, image_path]
                else:
                    edit_paths = [image_path]
                return self._call_nb3_interactions(
                    full_prompt=full_prompt,
                    image_paths=edit_paths,
                    width=width,
                    height=height,
                    background=background,
                    image_task=image_task,
                )

            if self.use_sdk and self._sdk_supports_image_config_extras(background=background, image_task=image_task):
                return self._edit_with_sdk(
                    image_path,
                    full_prompt,
                    mask_path,
                    reference_image_path,
                    width,
                    height,
                    background=background,
                    image_task=image_task,
                )
            else:
                return self._edit_with_rest(
                    image_path,
                    full_prompt,
                    mask_path,
                    reference_image_path,
                    width,
                    height,
                    background=background,
                    image_task=image_task,
                )
        
        except Exception as e:
            if isinstance(e, GeminiAPIError):
                raise
            raise GeminiAPIError(f"Image edit failed: {str(e)}")
    
    def _build_edit_prompt(
        self,
        user_prompt: str,
        has_mask: bool = False,
        has_reference: bool = False,
        background: Optional[str] = None,
        image_task: Optional[str] = None,
    ) -> str:
        """Build prompt for image editing using structured JSON schema."""
        import json

        # Direct Upscale mode (Nano Banana 3 native task: UPSCALE)
        if _normalize_image_task(image_task) == "UPSCALE":
            base = (
                "Upscale this image cleanly to the target resolution while preserving exact composition, "
                "object shapes, fine details, colors, lighting, aspect ratio, and alpha transparency (if present). "
                "Do not add, remove, or alter scene elements."
            )
            extra = (user_prompt or "").strip()
            if extra and extra not in {"[UPSCALE]", "[REMOVE_BACKGROUND]", "[FINALIZE_COMPOSITE]"}:
                return f"{base}\n\nADDITIONAL_DETAILS: {extra}"
            return base

        # One-click Object Segmentation / Background Removal mode (Nano Banana 3 native RGBA alpha)
        if user_prompt == "[REMOVE_BACKGROUND]":
            prompt_schema = {
                "role": "object_segmentation_cutout",
                "objective": "Segment the primary foreground subject(s) onto a completely transparent RGBA background",
                "ABSOLUTE_RULES": [
                    "Isolate the main foreground subject(s) cleanly onto a fully transparent background (alpha = 0)",
                    "PRESERVE the foreground subject's exact pixels, colors, lighting, proportions, and silhouette",
                    "Keep delicate edges natural: anti-aliased silhouettes, hair, fur, semi-transparent glass, and fine edges",
                    "DO NOT add new objects, backdrops, drop shadows, or solid color fills behind the cutout",
                ],
                "output": "RGBA PNG cutout with alpha = 0 for all background pixels",
            }
            return f"PROMPT_SCHEMA:\n{json.dumps(prompt_schema, ensure_ascii=False, indent=2)}"
        
        # Special finalization mode
        if user_prompt == "[FINALIZE_COMPOSITE]":
            prompt_schema = {
                "role": "professional_photo_retoucher",
                "objective": "Transform a rough composited image into a seamless, professionally lit photograph",
                "context": (
                    "This image was created by compositing multiple AI-edited layers together. "
                    "It likely has VISIBLE PROBLEMS: mismatched lighting between areas, color temperature shifts, "
                    "hard seam lines where edits overlap, inconsistent shadows, objects that look 'pasted on' "
                    "rather than naturally placed, and shading that doesn't match across the image. "
                    "Your job is to fix ALL of these problems and make the image look like a single, "
                    "professionally shot photograph."
                ),
                "ABSOLUTE_RULES": [
                    "PRESERVE every object's position, size, and shape exactly — DO NOT move, scale, or remove anything",
                    "PRESERVE the overall composition and framing exactly",
                    "DO NOT add new objects or elements that are not already in the image",
                    "ONLY modify: lighting, shadows, color grading, shading, edge blending, atmosphere"
                ],
                "execution_steps": [
                    "PASS 1 — FIND AND FIX SEAMS:",
                    "  Look for hard edges, halos, or abrupt transitions where different edits meet",
                    "  Smooth these transitions so they are completely invisible",
                    "  Remove any white/dark halos around pasted elements",
                    "  Feather any sharp cutout edges into the surrounding area",
                    "",
                    "PASS 2 — UNIFY LIGHTING DIRECTION:",
                    "  Determine the single dominant light source direction from the scene",
                    "  Make ALL objects cast shadows in the SAME direction with the SAME hardness",
                    "  Fix any object that has light coming from a different direction than the rest",
                    "  Ensure specular highlights on surfaces are consistent with the light direction",
                    "",
                    "PASS 3 — FIX SHADOWS AND GROUNDING:",
                    "  Add proper contact shadows under EVERY object touching a surface",
                    "  Add ambient occlusion in crevices, corners, and where objects meet surfaces",
                    "  Make shadows darker near contact points, softer further away",
                    "  Ensure objects look like they have physical weight and sit ON surfaces, not hover above them",
                    "  Add subtle light bounce from bright surfaces onto nearby objects",
                    "",
                    "PASS 4 — UNIFY COLOR AND EXPOSURE:",
                    "  Choose ONE consistent color temperature for the entire image (warm, neutral, or cool)",
                    "  Grade ALL objects and surfaces to match this single temperature",
                    "  Fix any areas that are too bright or too dark compared to their surroundings",
                    "  Match saturation levels across the whole image — no oversaturated or desaturated patches",
                    "  Add subtle color spill: nearby colored objects should slightly tint their neighbors",
                    "",
                    "PASS 5 — IMPROVE SHADING AND DEPTH:",
                    "  Add atmospheric perspective: objects further away should be slightly hazier and less contrasty",
                    "  Ensure proper depth-of-field consistency across the image",
                    "  Add subtle volumetric light if the scene has visible light sources (windows, lamps, sun)",
                    "  Make surfaces look 3D with proper shading gradients — avoid flat, unshaded areas",
                    "",
                    "PASS 6 — FINAL POLISH:",
                    "  Unify sharpness: all objects at the same depth should have the same sharpness level",
                    "  Add very subtle uniform film grain for photographic realism",
                    "  Apply cohesive color grading to tie everything together (like a single camera + lens)",
                    "  Final check: scan the entire image for any remaining seams, halos, or color mismatches"
                ],
                "quality_check": {
                    "FAIL_conditions": [
                        "Any visible seam or hard edge between composited areas",
                        "Any halo (bright or dark outline) around objects",
                        "Shadows pointing in different directions",
                        "Objects appearing to float above surfaces (no contact shadow)",
                        "Color temperature mismatch between different areas of the image",
                        "Flat/unshaded surfaces that look fake",
                        "Brightness jumps between adjacent areas"
                    ],
                    "PASS_conditions": [
                        "Image looks like a single photograph taken with one camera",
                        "All lighting is consistent and directional",
                        "All shadows match in direction and softness",
                        "Color grading feels unified end-to-end",
                        "No trace of compositing visible anywhere"
                    ]
                }
            }
            return f"PROMPT_SCHEMA:\n{json.dumps(prompt_schema, ensure_ascii=False, indent=2)}"
        
        if has_mask and has_reference:
            prompt_schema = {
                "role": "masked_object_placement",
                "objective": "Place reference object into the masked area, completely erasing any sketches or brush marks",
                "inputs": {
                    "image_1": {
                        "type": "reference_image",
                        "contains": "object to extract and place into scene"
                    },
                    "image_2": {
                        "type": "target_scene",
                        "note": "May contain rough brush strokes or drawn outlines in the edit area — these are TEMPORARY guides and must be COMPLETELY REMOVED"
                    },
                    "image_3": {
                        "type": "mask",
                        "black_pixels": "protected area — DO NOT TOUCH",
                        "colored_pixels": "edit zone — replace everything here including any drawn marks"
                    }
                },
                "ABSOLUTE_RULES": [
                    "EVERYTHING outside the mask (black area) must remain PIXEL-PERFECT UNCHANGED",
                    "Inside the mask: COMPLETELY ERASE all brush strokes, drawn lines, outlines, and sketches",
                    "Inside the mask: NO trace of any hand-drawn marks may remain in the final output",
                    "CRITICAL LOCATION BINDING: The colored area in the mask represents the EXACT AND EXCLUSIVE coordinates for the reference object. DO NOT draw the object outside of this colored area.",
                    "DO NOT hallucinate other characters or objects in the unmasked areas.",
                    "The placed object must be re-lit to match the scene lighting exactly",
                    "Cast proper shadows from the placed object matching scene light direction",
                    "Blend edges between mask boundary and scene seamlessly — no visible seam"
                ],
                "execution_steps": [
                    "1. Identify the mask boundary — everything outside is LOCKED and immune to changes",
                    "2. Inside mask: wipe the area clean — remove ALL sketch marks, brush strokes, drawn outlines",
                    "3. Extract the object from reference image",
                    "4. Place object strictly WITHIN the exact pixel coordinates of the colored mask area. Scale it to fit naturally inside those bounds.",
                    "5. Re-light the object: match scene light direction, color temperature, shadow hardness",
                    "6. Add contact shadows and ambient occlusion under the placed object",
                    "7. Match depth-of-field and color grading with the surrounding scene",
                    "8. Feather edges at mask boundary for seamless integration"
                ],
                "conflict_resolution": "user_prompt (how it looks) > mask_location (WHERE IT GOES, IMMUTABLE) > reference_object"
            }
            base_prompt = f"PROMPT_SCHEMA:\n{json.dumps(prompt_schema, ensure_ascii=False, indent=2)}"
        elif has_mask:
            prompt_schema = {
                "role": "inpainting",
                "objective": "Replace masked area with photorealistic content — ERASE all drawn marks completely",
                "context": "The user painted/drew in the masked area as a TEMPORARY guide. These marks (brush strokes, outlines, sketches) are NOT part of the desired output and MUST be fully removed.",
                "inputs": {
                    "image_1": {
                        "type": "photo_with_user_drawings",
                        "note": "Contains temporary brush strokes or drawn shapes in the edit area — these are GUIDES ONLY, not desired content"
                    },
                    "image_2": {
                        "type": "mask",
                        "black_pixels": "protected area — DO NOT TOUCH even a single pixel",
                        "colored_pixels": "edit zone — replace EVERYTHING here including any drawn marks"
                    }
                },
                "ABSOLUTE_RULES": [
                    "EVERYTHING outside the mask (black area) must remain PIXEL-PERFECT UNCHANGED — not a single pixel modified",
                    "Inside the mask: COMPLETELY DELETE all brush strokes, drawn lines, sketched outlines, painted marks",
                    "Inside the mask: generate CLEAN photorealistic content — NO residual sketch marks, NO brush texture, NO drawn outlines",
                    "CRITICAL LOCATION BINDING: You are strictly forbidden from spawning or drawing new objects outside the colored region of the mask.",
                    "The generated content must match the surrounding image seamlessly: same lighting, same perspective, same color temperature",
                    "DO NOT keep, enhance, or trace over any user drawings — they must VANISH entirely",
                    "DO NOT leave any colored brush residue from the user's painting tools",
                    "The output inside the mask must look as if it was part of the original photograph"
                ],
                "execution_steps": [
                    "1. Identify mask boundary — all black pixels are LOCKED and IMMUTABLE",
                    "2. Inside mask: identify and catalog ALL user-drawn marks (brush strokes, outlines, colored areas)",
                    "3. ERASE every single drawn mark — leave NO trace whatsoever",
                    "4. Analyze the surrounding unmasked image: determine lighting direction, color temperature, perspective, depth-of-field",
                    "5. Generate new photorealistic content STRICTLY inside the boundaries of the mask. NEVER spawn objects elsewhere.",
                    "6. Ensure seamless blending at mask edges — no visible boundary, no color shift, no sharpness mismatch",
                    "7. Final check: verify ZERO residual brush marks or drawn outlines remain"
                ],
                "quality_check": {
                    "FAIL_conditions": [
                        "Any visible brush stroke remaining",
                        "Any drawn outline or sketch line visible",
                        "Any color from user's painting tools still present",
                        "Visible seam at mask boundary",
                        "Lighting mismatch with surrounding area",
                        "An object was generated outside the mask boundaries"
                    ]
                }
            }
            base_prompt = f"PROMPT_SCHEMA:\n{json.dumps(prompt_schema, ensure_ascii=False, indent=2)}"
        elif has_reference:
            prompt_schema = {
                "role": "object_integration",
                "objective": "Photorealistic integration of reference object into scene",
                "context": "Professional compositing — object must look like it was photographed in the scene",
                "inputs": {
                    "image_1": {
                        "type": "reference",
                        "extract": ["shape", "structure", "identity"],
                        "ignore": ["original lighting", "original background", "original color grading"]
                    },
                    "image_2": {
                        "type": "target_scene",
                        "analyze": ["light_direction", "color_temperature", "shadow_hardness", "ambient_light", "perspective"]
                    }
                },
                "ABSOLUTE_RULES": [
                    "PRESERVE the target scene composition exactly — do NOT rearrange existing objects",
                    "Re-light the reference object to match the scene — NEVER keep original reference lighting",
                    "Cast proper shadows from the object matching scene light direction and softness",
                    "Match color grading and white balance of the scene exactly",
                    "The result must look like a single photograph — NO 'pasted on' appearance"
                ],
                "integration_steps": [
                    "Analyze scene lighting: direction, intensity, color temperature, shadow characteristics",
                    "Extract object identity and shape from reference",
                    "Place object naturally in the scene at user-specified or logical location",
                    "Re-light completely: apply scene light direction, match color temperature, proper shadows",
                    "Add contact shadows and ambient occlusion under the object",
                    "Match depth-of-field blur if object is at different depth than focus plane",
                    "Apply scene's color grading uniformly to the placed object",
                    "Feather edges for invisible integration"
                ],
                "success_criteria": ["looks_photographed_in_scene", "matched_lighting", "matched_colors", "correct_shadows", "no_visible_edges"]
            }
            base_prompt = f"PROMPT_SCHEMA:\n{json.dumps(prompt_schema, ensure_ascii=False, indent=2)}"
        else:
            prompt_schema = {
                "role": "image_refinement",
                "objective": "Apply targeted improvements to existing image based on user instructions",
                "inputs": {
                    "image_1": {
                        "type": "base_image",
                        "preserve_strictly": ["composition", "camera_angle", "object_positions", "overall_layout"]
                    }
                },
                "ABSOLUTE_RULES": [
                    "PRESERVE composition, camera angle, and object positions exactly",
                    "DO NOT add new objects unless user explicitly requests it",
                    "DO NOT remove objects unless user explicitly requests it",
                    "Apply user's instructions precisely — do not over-interpret or hallucinate changes"
                ],
                "execution_steps": [
                    "Understand current image composition and content",
                    "Apply ONLY the changes described in user's instructions",
                    "Keep all unchanged areas pixel-perfect identical",
                    "Make changes look natural and cohesive with the rest of the image"
                ]
            }
            base_prompt = f"PROMPT_SCHEMA:\n{json.dumps(prompt_schema, ensure_ascii=False, indent=2)}"
        
        bg = _normalize_background(background)
        if bg == "TRANSPARENT":
            base_prompt = (
                f"{base_prompt}\n\n"
                "TRANSPARENT_BACKGROUND_REQUIREMENT: Output an RGBA PNG with a fully transparent background "
                "(alpha = 0) outside the foreground subject(s). Preserve clean anti-aliased edges and transparency."
            )

        if user_prompt.strip():
            return f"{base_prompt}\n\nUSER'S EDIT INSTRUCTIONS:\n{user_prompt.strip()}"
        else:
            return base_prompt
    
    def _edit_with_sdk(
        self,
        image_path: str,
        prompt: str,
        mask_path: str = None,
        reference_path: str = None,
        width: int = 0,
        height: int = 0,
        background: Optional[str] = None,
        image_task: Optional[str] = None,
    ) -> Tuple[bytes, str]:
        """Edit image using SDK"""
        try:
            if not PIL_AVAILABLE:
                print("[GEMINI] PIL not available, switching to REST")
                self.use_sdk = False
                self._setup_rest_fallback()
                return self._edit_with_rest(
                    image_path,
                    prompt,
                    mask_path,
                    reference_path,
                    width,
                    height,
                    background=background,
                    image_task=image_task,
                )
            
            print("[GEMINI] Loading images for editing...")
            
            # Load original image
            original_image = Image.open(image_path)
            print(f"[GEMINI] Original image: {original_image.size}, mode: {original_image.mode}")
            
            # Add dimensions to prompt if specified
            orig_w, orig_h = original_image.size
            target_w = width if width > 0 else orig_w
            target_h = height if height > 0 else orig_h
            prompt_with_dims = f"{prompt}\n\nOUTPUT_DIMENSIONS: {target_w}x{target_h} pixels (preserve this aspect ratio)"
            
            # Build contents - order matters!
            # CRITICAL: For style transfer, reference comes FIRST!
            contents = [prompt_with_dims]
            
            # Add reference FIRST if provided (for style transfer priority)
            if reference_path:
                reference_image = Image.open(reference_path)
                contents.append(reference_image)
                print(f"[GEMINI] Reference image FIRST: {reference_image.size}")
            
            # Add original image SECOND
            contents.append(original_image)
            print(f"[GEMINI] Original image SECOND: {original_image.size}")
            
            # Add mask LAST if provided (for inpainting)
            if mask_path:
                mask_image = Image.open(mask_path)
                # Convert mask to correct format (white = edit)
                if mask_image.mode != 'L':
                    mask_image = mask_image.convert('L')
                contents.append(mask_image)
                print(f"[GEMINI] Mask image LAST: {mask_image.size}")
            
            print(f"[GEMINI] Sending edit request to {self.model}...")
            print(f"[GEMINI] Order: prompt → {'reference → ' if reference_path else ''}original → {'mask' if mask_path else ''}")
            
            # Determine resolution
            if width > 0 and height > 0:
                resolution_str = _determine_resolution(width, height)
                aspect_ratio_str = _calculate_aspect_ratio(width, height)
                print(f"[GEMINI] Edit Resolution (Forced): {width}x{height} -> {resolution_str}")
            else:
                w, h = original_image.size
                resolution_str = _determine_resolution(w, h)
                aspect_ratio_str = _calculate_aspect_ratio(w, h)
                print(f"[GEMINI] Edit Resolution (Auto): {w}x{h} -> {resolution_str}")
            
            print(f"[GEMINI] Edit aspect ratio: {aspect_ratio_str}, background: {background or 'default'}, task: {image_task or 'default'}")
            
            config = self._build_sdk_config(
                resolution_str,
                aspect_ratio_str,
                temperature=0.7,
                background=background,
                image_task=image_task,
            )
            
            # Make API call
            response = self.client.models.generate_content(
                model=self.model,
                contents=contents,
                config=config
            )
            
            print("[GEMINI] Edit response received")
            
            return self._extract_sdk_response_image(response)
            
        except Exception as e:
            if isinstance(e, GeminiAPIError):
                raise
            print(f"[GEMINI] SDK edit error: {e}, falling back to REST")
            self.use_sdk = False
            self._setup_rest_fallback()
            return self._edit_with_rest(
                image_path,
                prompt,
                mask_path,
                reference_path,
                width,
                height,
                background=background,
                image_task=image_task,
            )
    
    def _edit_with_rest(
        self,
        image_path: str,
        prompt: str,
        mask_path: str = None,
        reference_path: str = None,
        width: int = 0,
        height: int = 0,
        background: Optional[str] = None,
        image_task: Optional[str] = None,
    ) -> Tuple[bytes, str]:
        """Edit image using REST API"""
        try:
            print("[GEMINI] Editing with REST API...")
            
            # Encode images
            with open(image_path, 'rb') as f:
                image_base64 = base64.b64encode(f.read()).decode('utf-8')
            
            # Build parts - order matters!
            # CRITICAL: Reference FIRST for style transfer priority
            parts = [{"text": prompt}]
            
            # Add reference FIRST if provided (style priority)
            if reference_path:
                with open(reference_path, 'rb') as f:
                    reference_base64 = base64.b64encode(f.read()).decode('utf-8')
                parts.append({
                    "inline_data": {
                        "mime_type": MIME_PNG,
                        "data": reference_base64
                    }
                })
                print("[GEMINI] Reference image added FIRST (style priority)")
            
            # Add original image SECOND
            parts.append({
                "inline_data": {
                    "mime_type": MIME_PNG,
                    "data": image_base64
                }
            })
            print("[GEMINI] Original image added SECOND")
            
            # Add mask if provided (LAST)
            if mask_path:
                with open(mask_path, 'rb') as f:
                    mask_base64 = base64.b64encode(f.read()).decode('utf-8')
                parts.append({
                    "inline_data": {
                        "mime_type": MIME_PNG,
                        "data": mask_base64
                    }
                })
                print("[GEMINI] Mask image added")
            
            # Make REST request
            base_url = getattr(self, "base_url", "https://generativelanguage.googleapis.com/v1beta")
            rest_model = f"models/{self._model_name}"
            url = f"{base_url}/{rest_model}:generateContent?key={self.api_key}"
            headers = {
                'Content-Type': 'application/json',
                'X-Goog-Api-Client': 'python-blender-addon',
            }
            
            # Determine resolution and aspect ratio for REST
            resolution_str = "1K"
            aspect_ratio_str = "1:1"

            if width > 0 and height > 0:
                # User forced resolution
                resolution_str = _determine_resolution(width, height)
                aspect_ratio_str = _calculate_aspect_ratio(width, height)
                print(f"[GEMINI] REST Edit Resolution (Forced): {width}x{height} -> {resolution_str}, Aspect: {aspect_ratio_str}")
            else:
                # Auto-detect
                try:
                    if PIL_AVAILABLE:
                        with Image.open(image_path) as img:
                            w, h = img.size
                            resolution_str = _determine_resolution(w, h)
                            aspect_ratio_str = _calculate_aspect_ratio(w, h)
                            print(f"[GEMINI] REST Edit Resolution (Auto): {w}x{h} -> {resolution_str}, Aspect: {aspect_ratio_str}")
                except Exception as e:
                    print(f"[GEMINI] Could not detect image size for REST: {e}")

            image_config = self._build_image_config_payload(
                resolution_str,
                aspect_ratio_str,
                background=background,
                image_task=image_task,
            )
            
            payload = {
                "contents": [{"parts": parts}],
                "generationConfig": {
                    "temperature": 0.7,  # Lower temperature for more faithful edits
                    "maxOutputTokens": 32768,
                    "candidateCount": 1,
                    "responseModalities": ["IMAGE"],
                    "imageConfig": image_config,
                }
            }
            
            print("[GEMINI] Sending REST edit request...")
            status_code, _, resp_text = _post_json_rest(url, headers, payload, timeout=300)
            
            if status_code != 200:
                raise GeminiAPIError(f"Edit request failed: {status_code} - {resp_text[:300]}")
            
            # Parse response (same as generate_with_rest)
            result = json.loads(resp_text)
            
            if 'candidates' not in result or not result['candidates']:
                raise GeminiAPIError("No candidates in edit response")
            
            parts = result['candidates'][0]['content']['parts']
            
            # Find image part
            for part in parts:
                inline_data_key = None
                if 'inline_data' in part:
                    inline_data_key = 'inline_data'
                elif 'inlineData' in part:
                    inline_data_key = 'inlineData'
                
                if inline_data_key:
                    inline_data = part[inline_data_key]
                    data_key = None
                    if 'data' in inline_data:
                        data_key = 'data'
                    elif 'bytes' in inline_data:
                        data_key = 'bytes'
                    
                    if data_key and inline_data[data_key]:
                        image_data = base64.b64decode(inline_data[data_key])
                        mime_type = inline_data.get('mime_type', inline_data.get('mimeType', MIME_PNG))
                        print(f"[GEMINI] Edited image: {len(image_data)} bytes, format: {mime_type}")
                        
                        # Verify image is not corrupted
                        if PIL_AVAILABLE:
                            try:
                                from PIL import Image as PILImage
                                from io import BytesIO
                                test_img = PILImage.open(BytesIO(image_data))
                                print(f"[GEMINI] Image verified: {test_img.size}, mode: {test_img.mode}")
                                
                                # Convert unsupported modes safely while preserving RGBA alpha
                                if test_img.mode not in ('RGB', 'RGBA'):
                                    converted = _normalize_pil_mode(test_img)
                                    print(f"[GEMINI] Converting from {test_img.mode} to {converted.mode}")
                                    
                                    # Re-encode to PNG (standard sRGB)
                                    output = BytesIO()
                                    converted.save(output, format='PNG')
                                    image_data = output.getvalue()
                                    print(f"[GEMINI] Converted image: {len(image_data)} bytes")
                            except Exception as e:
                                print(f"[GEMINI] Warning: Could not verify image: {e}")
                        
                        return image_data, mime_type
            
            raise GeminiAPIError("No image found in edit response")
            
        except Exception as e:
            if isinstance(e, GeminiAPIError):
                raise
            if requests is not None and isinstance(e, requests.RequestException):
                raise GeminiAPIError(f"Network error during edit: {str(e)}")
            raise GeminiAPIError(f"Edit failed: {str(e)}")

def get_api_key() -> Optional[str]:
    """Get API key from environment variable or addon preferences.
    
    Priority:
    1. GEMINI_API_KEY environment variable (most secure)
    2. Addon Preferences (persists across sessions)
    
    Note: API key is NOT stored in .blend files for security (Issue #1 fix).
    """
    # 1. Environment variable (highest priority - most secure)
    api_key = os.environ.get('GEMINI_API_KEY', '').strip()
    if api_key:
        return api_key
    
    # 2. Addon preferences
    import bpy
    try:
        prefs = bpy.context.preferences.addons[__package__].preferences
        if hasattr(prefs, 'api_key') and prefs.api_key.strip():
            return prefs.api_key.strip()
    except Exception:
        pass
    
    return None


def get_api_key_status() -> Optional[dict]:
    """Get API key source for UI display (does not return the actual key)."""
    # Check environment variable
    if os.environ.get('GEMINI_API_KEY', '').strip():
        return {"source": "Environment Variable (GEMINI_API_KEY)"}
    
    # Check addon preferences  
    import bpy
    try:
        prefs = bpy.context.preferences.addons[__package__].preferences
        if hasattr(prefs, 'api_key') and prefs.api_key.strip():
            return {"source": "Addon Preferences"}
    except Exception:
        pass
    
    return None
