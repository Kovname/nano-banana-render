"""
Custom Render Engine for Nano Banana
Registers 'Nano Banana' in Blender's Render Engine dropdown.

Architecture:
  F12 → BananaOTRender (pre-captures viewport via opengl) →
  stores path → triggers bpy.ops.render.render →
  NanoBananaRenderEngine.render() picks up stored capture →
  calls Gemini API → loads result

This avoids the render-lock issue where opengl() fails during F12.
"""

import bpy
import math
import os
import sys
import threading
import time
import tempfile
import shutil
import re
import uuid
from datetime import datetime

from . import auth_utils
from . import render_overlay

LOGIN_EXPIRED_MSG = "Nanode login expired. Log in with Google again."
_RENDER_RESULT_NAME = "Render Result"
_NANODE_AI_STATUS_PREFIX = "Nanode AI · "
from .model_config import (
    DEFAULT_VIDEO_MODEL,
    MODEL_MAP,
    get_unsupported_resolution_message,
    is_omni_model,
    normalize_background_mode,
    supports_image_resolution,
    supports_native_alpha,
)

# Model name mapping

# Module-level storage for pre-captured viewport image
_pre_capture = {
    'path': None,
    'ready': False,
    'engine': None,
    'media_type': 'image',
    'source_mode': 'EEVEE',
    'input_mode': 'FRAME',
    'reference_paths': [],
    'style_reference_index': None,
    'temp_dir': None,
    'debug_path': None,
    'request_id': None,
}

NANODE_RENDER_ENGINES = {'NANO_BANANA', 'NANODE_OMNI'}
_omni_polling_job_ids = set()
_omni_runtime_generation = 0
_omni_submission_active = False
_omni_autotrigger_pending = False
_omni_last_submission_finished_at = 0.0
_OMNI_SUBMISSION_COOLDOWN_SECONDS = 5.0
_render_view_state = {
    "result_ready": False,
}


def _list_process_visible_hwnds_win32() -> dict[int, str]:
    """Return {hwnd: title} for visible top-level windows belonging to this Blender process (Windows only)."""
    if sys.platform != "win32":
        return {}
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        my_pid = os.getpid()
        found: dict[int, str] = {}

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _enum_cb(hwnd, _lparam):
            if user32.IsWindowVisible(hwnd):
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value == my_pid:
                    length = user32.GetWindowTextLengthW(hwnd)
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buf, length + 1)
                    found[int(hwnd)] = buf.value
            return True

        user32.EnumWindows(_enum_cb, 0)
        return found
    except Exception:
        return {}


def _maximize_render_window_win32(pre_hwnds: set[int]) -> bool:
    """Maximize Blender's popup Render window on Windows. Returns True if a maximize was triggered."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        user32 = ctypes.windll.user32
        cur = _list_process_visible_hwnds_win32()
        target_hwnd = None

        # Priority 1: brand-new popup window created right after invoking F12
        for hwnd in cur:
            if hwnd not in pre_hwnds:
                target_hwnd = hwnd
                break

        # Priority 2: already-open secondary Render popup window
        if target_hwnd is None and len(cur) > 1:
            for hwnd, title in cur.items():
                low = title.lower()
                if "blender render" in low or "рендер" in low:
                    target_hwnd = hwnd
                    break

        if target_hwnd is not None and not user32.IsZoomed(target_hwnd):
            user32.ShowWindow(target_hwnd, 3)  # SW_MAXIMIZE
            return True
    except Exception as exc:
        print(f"[NANO BANANA] Could not maximize render window: {exc}")
    return False


def _get_render_result_window_region(area):
    if area.type != 'IMAGE_EDITOR':
        return None
    space = next((s for s in area.spaces if s.type == 'IMAGE_EDITOR'), None)
    img = getattr(space, "image", None) if space else None
    if not img or img.type != 'RENDER_RESULT':
        return None
    region = next((r for r in area.regions if r.type == 'WINDOW'), None)
    if not region or region.width < 16 or region.height < 16:
        return None
    return region


def _iter_render_result_editor_regions():
    wm = bpy.context.window_manager
    if not wm:
        return
    for win in wm.windows:
        for area in win.screen.areas:
            region = _get_render_result_window_region(area)
            if region is not None:
                yield win, area, region


def _fit_render_result_in_editors() -> tuple[bool, tuple[int, int]]:
    """Fit Render Result cleanly into every Image Editor currently displaying it.
    Returns (fitted, (region_w, region_h)).
    """
    fitted = False
    last_reg_size = (0, 0)
    try:
        for win, area, region in _iter_render_result_editor_regions():
            # Never pass screen=win.screen here: Blender 5.2 forbids overriding temporary Render screens!
            with bpy.context.temp_override(window=win, area=area, region=region):
                res = bpy.ops.image.view_all(fit_view=True)
            if 'FINISHED' in res:
                fitted = True
                last_reg_size = (int(region.width), int(region.height))
            area.tag_redraw()
    except Exception as exc:
        print(f"[NANO BANANA] Auto-fit render view skipped: {exc}")
    return fitted, last_reg_size


def _advance_maximize_phase(state: dict, pre_hwnds: set[int]):
    if not state["maximized"]:
        if _maximize_render_window_win32(pre_hwnds):
            state["maximized"] = True
            state["wait_after_max"] = 2
            return 0.05
        if state["ticks"] >= 5:
            state["maximized"] = True
    if state["wait_after_max"] > 0:
        state["wait_after_max"] -= 1
        return 0.05
    return None


def _step_maximize_and_fit_render_window(state: dict, pre_hwnds: set[int]):
    state["ticks"] += 1
    if state["ticks"] > 50:
        return None

    wait_delay = _advance_maximize_phase(state, pre_hwnds)
    if wait_delay is not None:
        return wait_delay

    if not _render_view_state["result_ready"] and state["ticks"] < 25:
        return 0.04

    fitted, reg_size = _fit_render_result_in_editors()
    if not fitted:
        return 0.05

    # Re-fit once if the OS window finished maximizing right after our first fit
    if state["fitted_size"] is None:
        state["fitted_size"] = reg_size
        state["confirm_ticks"] = 1
        return 0.08
    if reg_size != state["fitted_size"] and state["confirm_ticks"] < 3:
        state["fitted_size"] = reg_size
        state["confirm_ticks"] += 1
        return 0.08
    return None


def _schedule_maximize_and_fit_render_window(pre_hwnds: set[int]) -> None:
    """Maximize newly opened Render Window and fit Render Result neatly on screen once dimensions settle."""
    state = {
        "maximized": False,
        "wait_after_max": 0,
        "fitted_size": None,
        "confirm_ticks": 0,
        "ticks": 0,
    }

    def _tick():
        return _step_maximize_and_fit_render_window(state, pre_hwnds)

    bpy.app.timers.register(_tick, first_interval=0.02)


def _measure_image_region_rect(region):
    if not region or region.width < 16 or region.height < 16:
        return None
    try:
        x0, y0 = region.view2d.view_to_region(0.0, 0.0, clip=False)
        x1, y1 = region.view2d.view_to_region(1.0, 1.0, clip=False)
        sw = abs(float(x1) - float(x0))
        sh = abs(float(y1) - float(y0))
        if sw > 8.0 and sh > 8.0:
            return (0.5 * (float(x0) + float(x1)), 0.5 * (float(y0) + float(y1)), sw, sh)
    except Exception:
        return None
    return None


def _align_image_center_after_redraw(win, area, region, space, ai_img, old_cx: float, old_cy: float) -> None:
    try:
        if space.image == ai_img:
            nx0, ny0 = region.view2d.view_to_region(0.0, 0.0, clip=False)
            nx1, ny1 = region.view2d.view_to_region(1.0, 1.0, clip=False)
            new_cx = 0.5 * (float(nx0) + float(nx1))
            new_cy = 0.5 * (float(ny0) + float(ny1))
            new_sw = max(1.0, abs(float(nx1) - float(nx0)))
            new_sh = max(1.0, abs(float(ny1) - float(ny0)))
            if abs(new_cx - old_cx) + abs(new_cy - old_cy) > 2.0:
                dx_norm = (new_cx - old_cx) / new_sw
                dy_norm = (new_cy - old_cy) / new_sh
                with bpy.context.temp_override(window=win, area=area, region=region):
                    bpy.ops.image.view_pan(offset=(dx_norm, dy_norm))
                area.tag_redraw()
    except Exception:
        pass


def _swap_image_preserving_rect(win, area, space, ai_img) -> None:
    """Swap space.image to ai_img while keeping the exact on-screen bounding box (zero zoom jump)."""
    region = next((r for r in area.regions if r.type == 'WINDOW'), None)
    old_rect = _measure_image_region_rect(region)

    space.image = ai_img
    if ai_img.channels == 4 and hasattr(space, "display_channels"):
        space.display_channels = 'COLOR_ALPHA'

    if not region or region.width < 16 or region.height < 16:
        return

    new_w = int(ai_img.size[0]) if len(ai_img.size) >= 2 else 0
    new_h = int(ai_img.size[1]) if len(ai_img.size) >= 2 else 0

    try:
        # Never pass screen=win.screen: Blender 5.2 forbids overriding temporary Render screens!
        with bpy.context.temp_override(window=win, area=area, region=region):
            if old_rect is None or new_w <= 0 or new_h <= 0:
                bpy.ops.image.view_all(fit_view=True)
                area.tag_redraw()
                return

            old_cx, old_cy, old_sw, old_sh = old_rect
            target_ratio = max(0.01, min(64.0, min(old_sw / float(new_w), old_sh / float(new_h))))
            bpy.ops.image.view_zoom_ratio(ratio=target_ratio)
        area.tag_redraw()

        # Optional 1-tick center alignment check after view2d redraws (preserves manual pan offsets too)
        bpy.app.timers.register(
            lambda: _align_image_center_after_redraw(win, area, region, space, ai_img, old_cx, old_cy),
            first_interval=0.02,
        )
    except Exception as exc:
        print(f"[NANO BANANA] Preserve image rect fallback: {exc}")


def _begin_omni_submission():
    global _omni_submission_active
    if (
        _omni_submission_active
        or time.monotonic() - _omni_last_submission_finished_at < _OMNI_SUBMISSION_COOLDOWN_SECONDS
    ):
        return False
    _omni_submission_active = True
    return True


def _finish_omni_submission(apply_cooldown=True):
    global _omni_submission_active, _omni_last_submission_finished_at
    _omni_submission_active = False
    if apply_cooldown:
        _omni_last_submission_finished_at = time.monotonic()
    else:
        _omni_last_submission_finished_at = 0.0


def _read_addon_beta_token(context=None) -> tuple[str, object]:
    ctx = context if context is not None else bpy.context
    prefs = ctx.preferences.addons.get(__package__)
    token = ""
    if prefs and hasattr(prefs.preferences, 'beta_token'):
        token = prefs.preferences.beta_token.strip()
    return token, prefs


def _reset_pre_capture(request_id=None) -> None:
    _pre_capture['ready'] = False
    _pre_capture['path'] = None
    _pre_capture['engine'] = None
    _pre_capture['reference_paths'] = []
    _pre_capture['style_reference_index'] = None
    _pre_capture['temp_dir'] = None
    _pre_capture['debug_path'] = None
    if request_id is not None:
        _pre_capture['request_id'] = request_id


def _should_use_transparent_capture(scene, props) -> bool:
    if not supports_native_alpha(props.ai_model):
        return False
    requested_bg = getattr(props, "background_mode", "AUTO")
    if requested_bg == 'TRANSPARENT':
        return True
    return requested_bg == 'AUTO' and bool(getattr(scene.render, "film_transparent", False))


def _has_ready_pre_capture(expected_engine: str) -> bool:
    return bool(
        _pre_capture.get('ready')
        and _pre_capture.get('path')
        and _pre_capture.get('engine') == expected_engine
    )


def _find_view3d_override() -> dict:
    wm = bpy.context.window_manager
    for win in wm.windows:
        for area in win.screen.areas:
            if area.type == 'VIEW_3D':
                return {"window": win, "screen": win.screen, "area": area}
    return {}


def _trigger_nano_banana_ai_render():
    try:
        override = _find_view3d_override()
        if override:
            with bpy.context.temp_override(**override):
                bpy.ops.banana.ai_render()
        else:
            bpy.ops.banana.ai_render()
    except Exception as e:
        print(f"[NANO BANANA] Auto-trigger failed: {e}")
    return None  # Don't repeat


def _resolve_background_param(scene, props):
    if not supports_native_alpha(props.ai_model):
        return None
    raw_bg = getattr(props, "background_mode", "AUTO")
    if raw_bg == 'AUTO' and bool(getattr(scene.render, "film_transparent", False)):
        return "transparent"
    return normalize_background_mode(raw_bg)


def _compute_request_dimensions(scene, props) -> tuple[int, int]:
    render = scene.render
    base_res = int(props.resolution) if hasattr(props, 'resolution') else 1024
    scene_aspect = render.resolution_x / render.resolution_y if render.resolution_y > 0 else 1.0
    if scene_aspect >= 1:
        return base_res, int(base_res / scene_aspect)
    return int(base_res * scene_aspect), base_res


def _dispatch_direct_key_ui_reset(scene) -> None:
    from . import threading_utils

    def _update_direct_ui():
        if hasattr(scene, 'gemini_render'):
            scene.gemini_render.beta_balance = -1
            scene.gemini_render.last_generation_id = 0
            scene.gemini_render.last_generation_rated = False

    threading_utils.execute_in_main_thread(_update_direct_ui)


def _notify_beta_balance_update(scene, worker_state: dict, is_direct_key: bool) -> None:
    if is_direct_key or worker_state["new_balance"] is None:
        return
    from . import threading_utils

    gen_id = worker_state["generation_id"]
    new_balance = worker_state["new_balance"]

    def _update_beta_ui():
        if hasattr(scene, 'gemini_render'):
            scene.gemini_render.beta_balance = new_balance
            scene.gemini_render.last_generation_id = int(gen_id) if gen_id else 0
            scene.gemini_render.last_generation_rated = False

    threading_utils.execute_in_main_thread(_update_beta_ui)


def _run_nano_banana_worker_thread(worker_state: dict, cfg: dict, prompt: str) -> None:
    try:
        from . import beta_api
        from .gemini_api import GeminiAPI

        is_color = (cfg["render_mode"] == 'EEVEE')
        if cfg["is_direct_key"]:
            gemini = GeminiAPI(api_key=cfg["token"], model=cfg["model_name"])
            img_bytes, _ = gemini.generate_image(
                depth_image_path=cfg["depth_path"],
                user_prompt=prompt,
                reference_image_path=cfg["reference_path"],
                is_color_render=is_color,
                width=cfg["width"],
                height=cfg["height"],
                background=cfg["background_param"],
            )
            worker_state["image_data"] = img_bytes
        else:
            prompt_builder = GeminiAPI.__new__(GeminiAPI)
            full_prompt = prompt_builder._build_prompt(
                prompt,
                has_reference=bool(cfg["reference_path"]),
                is_color_render=is_color,
                background=cfg["background_param"],
            )
            img_bytes, gen_id, new_bal = beta_api.generate(
                prompt=full_prompt,
                model=cfg["model_name"],
                input_image_path=cfg["depth_path"],
                reference_image_path=cfg["reference_path"],
                gen_type=cfg["gen_type"],
                width=cfg["width"],
                height=cfg["height"],
                user_prompt=prompt,
                background=cfg["background_param"],
            )
            worker_state["image_data"] = img_bytes
            worker_state["generation_id"] = gen_id
            worker_state["new_balance"] = new_bal
    except Exception as exc:
        worker_state["error"] = exc
    finally:
        worker_state["done"] = True


def _parse_no_credits_error(message) -> tuple[int, int]:
    try:
        import json
        detail = json.loads(message) if isinstance(message, str) and message.startswith('{') else {}
        return detail.get('credits_needed', 0), detail.get('credits_available', 0)
    except (ValueError, KeyError):
        return 0, 0


def _show_no_credits_popup_main_thread(credits_needed: int, credits_available: int) -> None:
    from . import threading_utils

    def _show_popup():
        try:
            bpy.ops.banana.show_no_credits_popup(
                'INVOKE_DEFAULT',
                credits_needed=credits_needed,
                credits_available=credits_available,
            )
        except Exception as ex:
            print(f"[NANO BANANA] Popup error: {ex}")

    threading_utils.execute_in_main_thread(_show_popup)


def _cleanup_render_temp_files(reference_path) -> None:
    if reference_path:
        try:
            os.unlink(reference_path)
        except OSError:
            pass
    from . import depth_utils
    try:
        depth_utils.DepthRenderer().cleanup_temp_files()
    except Exception:
        pass


class BananaOTRender(bpy.types.Operator):
    """Pre-capture viewport, then trigger F12 render engine"""
    bl_idname = "banana.ai_render"
    bl_label = "AI Render"
    bl_description = "Render using Nano Banana AI"

    def _cancel_with_error(self, msg: str):
        print(f"[NANO BANANA] Cancelled: {msg}")
        self.report({'ERROR'}, msg)
        return {'CANCELLED'}

    def _validate_common_inputs(self, context, scene, props):
        if not props:
            self._cancel_with_error("Nano Banana properties not found")
            return None

        token, prefs = _read_addon_beta_token(context)
        if not token:
            self._cancel_with_error("No beta token. Go to Edit → Preferences → Add-ons → Nano Banana")
            return None

        if not scene.camera:
            self._cancel_with_error("No active camera in scene")
            return None

        if not props.prompt.strip() or len(props.prompt.strip()) < 10:
            self._cancel_with_error("Prompt too short (minimum 10 characters)")
            return None

        return token, prefs

    def _validate_nanode_account(self, props, scene=None, is_omni: bool = False) -> bool:
        from . import beta_api
        try:
            account = beta_api.validate_nanode_token()
            if "balance" in account:
                props.beta_balance = int(account.get("balance") or 0)
            return True
        except beta_api.BetaAPIError as exc:
            message = (
                LOGIN_EXPIRED_MSG
                if beta_api.is_invalid_token_error(exc)
                else f"Nanode server check failed: {exc.message}"
            )
            if is_omni:
                _set_omni_status(scene, message)
            else:
                print(f"[NANO BANANA] Auth check failed ({exc.status_code}): {message}")
                props.status_text = message
            self.report({'ERROR'}, message)
            return False

    def _invoke_omni_render_op(self):
        try:
            result = bpy.ops.render.render('INVOKE_DEFAULT')
        except Exception:
            _cleanup_capture()
            _finish_omni_submission()
            raise
        if 'CANCELLED' in result:
            _cleanup_capture()
            _finish_omni_submission()
            self.report({'ERROR'}, "Omni render could not be started")
            return {'CANCELLED'}
        return {'FINISHED'}

    def _execute_omni_render(self, scene, props, token):
        is_nanode = auth_utils.is_nanode_token(token)
        is_personal = auth_utils.is_google_api_key(token)
        if not is_nanode and not is_personal:
            self.report({'ERROR'}, "Configure Nanode Login or a personal Google API key for Omni Engine")
            return {'CANCELLED'}

        if is_nanode and not self._validate_nanode_account(props, scene=scene, is_omni=True):
            return {'CANCELLED'}

        if not _begin_omni_submission():
            message = "Omni submission is busy. Wait a few seconds before trying again."
            _set_omni_status(scene, message)
            self.report({'WARNING'}, message)
            return {'CANCELLED'}

        _reset_pre_capture(request_id=uuid.uuid4().hex)
        try:
            capture = _prepare_omni_capture(scene, props)
            _pre_capture.update(capture)
            _pre_capture['engine'] = 'NANODE_OMNI'
            _pre_capture['ready'] = True
            print(f"[NANODE OMNI] Pre-capture done: {capture.get('path')}")
            if capture.get("debug_path"):
                _set_omni_status(scene, f"Source video saved: {capture.get('debug_path')}")
        except Exception as e:
            _finish_omni_submission()
            self.report({'ERROR'}, f"Omni capture failed: {e}")
            return {'CANCELLED'}

        return self._invoke_omni_render_op()

    def _capture_nano_banana_viewport(self, scene, props, enable_anim: bool):
        use_transparent_capture = _should_use_transparent_capture(scene, props)
        from . import depth_utils
        depth_renderer = depth_utils.DepthRenderer()
        _reset_pre_capture()
        overlay_depth_path = None

        try:
            if props.render_mode == 'DEPTH':
                print("[NANO BANANA] Pre-capturing depth map...")
                path = depth_renderer.render_depth_map_mist(
                    scene, props.mist_start, props.mist_depth, props.mist_falloff
                )
                overlay_depth_path = path
            else:
                print(f"[NANO BANANA] Pre-capturing EEVEE viewport (transparent={use_transparent_capture})...")
                path = depth_renderer.render_regular_eevee(scene, transparent_background=use_transparent_capture)
                if enable_anim:
                    overlay_depth_path = depth_renderer.render_overlay_depth_map(
                        scene, props.mist_start, props.mist_depth, props.mist_falloff, max_dim=320
                    )

            _pre_capture['path'] = path
            _pre_capture['ready'] = True
            _pre_capture['engine'] = 'NANO_BANANA'
            _pre_capture['media_type'] = 'image'
            _pre_capture['source_mode'] = props.render_mode
            _pre_capture['input_mode'] = 'FRAME'
            print(f"[NANO BANANA] Pre-capture done: {path}")
            return path, overlay_depth_path
        except Exception as e:
            print(f"[NANO BANANA] Viewport capture failed: {e}")
            self.report({'ERROR'}, f"Viewport capture failed: {e}")
            try:
                depth_renderer.cleanup_temp_files()
            except Exception:
                pass
            return None

    def _start_nano_banana_render(self, path: str, overlay_depth_path, props, enable_anim: bool):
        _render_view_state["result_ready"] = False
        pre_hwnds = set(_list_process_visible_hwnds_win32().keys())
        if enable_anim:
            render_overlay.start_overlay_main_thread(
                path,
                is_depth=(props.render_mode == 'DEPTH'),
                target_image_names={_RENDER_RESULT_NAME},
                match_render_result=True,
                depth_image_path=overlay_depth_path,
            )
        try:
            render_res = bpy.ops.render.render('INVOKE_DEFAULT')
        except Exception:
            if enable_anim:
                render_overlay.stop_overlay()
            raise
        if 'CANCELLED' in render_res:
            if enable_anim:
                render_overlay.stop_overlay()
        else:
            _schedule_maximize_and_fit_render_window(pre_hwnds)
        return {'FINISHED'}

    def _execute_nano_banana_render(self, scene, props, prefs, token):
        if auth_utils.is_nanode_token(token) and not self._validate_nanode_account(props):
            return {'CANCELLED'}
        if not supports_image_resolution(props.ai_model, getattr(props, "resolution", "1024")):
            return self._cancel_with_error(get_unsupported_resolution_message(props.ai_model))

        enable_anim = bool(getattr(prefs.preferences, "enable_render_animation", True)) if prefs else True
        captured = self._capture_nano_banana_viewport(scene, props, enable_anim)
        if captured is None:
            return {'CANCELLED'}
        path, overlay_depth_path = captured
        return self._start_nano_banana_render(path, overlay_depth_path, props, enable_anim)

    def execute(self, context):
        scene = context.scene
        engine = scene.render.engine
        props = scene.gemini_render if hasattr(scene, 'gemini_render') else None
        print(
            f"[NANO BANANA] banana.ai_render invoked "
            f"(engine={engine}, model={getattr(props, 'ai_model', '?')}, "
            f"res={getattr(props, 'resolution', '?')}, bg={getattr(props, 'background_mode', '?')})"
        )

        # If not Nano Banana engine, fall through to standard render
        if engine not in NANODE_RENDER_ENGINES:
            bpy.ops.render.render('INVOKE_DEFAULT')
            return {'FINISHED'}

        validated = self._validate_common_inputs(context, scene, props)
        if validated is None:
            return {'CANCELLED'}
        token, prefs = validated

        if engine == 'NANODE_OMNI':
            return self._execute_omni_render(scene, props, token)
        return self._execute_nano_banana_render(scene, props, prefs, token)


class NanoBananaRenderEngine(bpy.types.RenderEngine):
    """Custom render engine — uses pre-captured viewport data from BananaOTRender"""
    bl_idname = 'NANO_BANANA'
    bl_label = 'Nano Banana'
    bl_use_preview = False
    bl_use_shading_nodes_custom = False
    bl_use_eevee_viewport = True
    bl_use_gpu_context = False

    def _abort_animation_render(self, scene):
        message = "Render Animation is disabled for Nano Banana. Use AI Render once."
        live_scene = bpy.data.scenes.get(scene.name)
        if live_scene and hasattr(live_scene, "gemini_render"):
            live_scene.gemini_render.status_text = message
        _pre_capture['ready'] = False
        self.report({'ERROR'}, message)
        raise RuntimeError(message)

    def _schedule_fallback_ai_render(self, scene):
        print("[NANO BANANA] Render called without pre-capture — scheduling banana.ai_render()")
        render_w = int(scene.render.resolution_x * scene.render.resolution_percentage / 100)
        render_h = int(scene.render.resolution_y * scene.render.resolution_percentage / 100)
        result = self.begin_result(0, 0, render_w, render_h)
        self.end_result(result)
        bpy.app.timers.register(_trigger_nano_banana_ai_render, first_interval=0.5)

    def _prepare_render_config(self, scene, props) -> dict:
        from . import threading_utils

        depth_path = _pre_capture['path']
        _pre_capture['ready'] = False  # Consume
        render_mode = props.render_mode
        model_name = MODEL_MAP.get(props.ai_model, 'gemini-nano-banana-3')
        background_param = _resolve_background_param(scene, props)
        gen_type = 'render_eevee' if render_mode == 'EEVEE' else 'render_depth'
        subject_label = "depth map" if render_mode == 'DEPTH' else "image"
        self.update_stats("", f"Sending {subject_label} to {model_name}...")

        reference_path = threading_utils.save_reference_image_temp(scene)
        width, height = _compute_request_dimensions(scene, props)
        token, _ = _read_addon_beta_token()
        is_direct_key = auth_utils.is_google_api_key(token)
        if is_direct_key:
            _dispatch_direct_key_ui_reset(scene)

        render_w = max(1, int(scene.render.resolution_x * scene.render.resolution_percentage / 100))
        render_h = max(1, int(scene.render.resolution_y * scene.render.resolution_percentage / 100))
        return {
            "depth_path": depth_path,
            "render_mode": render_mode,
            "model_name": model_name,
            "status_label": f"{_NANODE_AI_STATUS_PREFIX}{model_name}",
            "background_param": background_param,
            "gen_type": gen_type,
            "reference_path": reference_path,
            "width": width,
            "height": height,
            "token": token,
            "is_direct_key": is_direct_key,
            "render_w": render_w,
            "render_h": render_h,
        }

    def _upload_crisp_preview(self, result, depth_path: str, render_w: int, render_h: int, scene) -> None:
        if depth_path and os.path.isfile(depth_path):
            try:
                with open(depth_path, "rb") as f:
                    preview_bytes = f.read()
                preview_linear = _decode_image_bytes_to_linear_rgba(preview_bytes, render_w, render_h, scene=scene)
                result.layers[0].passes["Combined"].rect.foreach_set(preview_linear)
                self.update_result(result)
            except Exception as exc:
                print(f"[NANO BANANA] Crisp preview upload skipped: {exc}")
        _render_view_state["result_ready"] = True

    def _poll_worker_until_done(self, worker_state: dict, result, render_start: float, status_label: str) -> bool:
        while not worker_state["done"]:
            if self.test_break():
                render_overlay.stop_overlay()
                self.end_result(result, cancel=True)
                return False

            elapsed_now = time.time() - render_start
            progress = min(0.95, 1.0 - math.exp(-elapsed_now / 12.0))
            self.update_progress(progress)
            self.update_stats("", status_label)
            time.sleep(0.08)
        return True

    def _handle_beta_api_error(self, exc, result, result_closed: bool) -> None:
        if not result_closed:
            self.end_result(result, cancel=True)
        if exc.status_code == 402:
            credits_needed, credits_available = _parse_no_credits_error(exc.message)
            _show_no_credits_popup_main_thread(credits_needed, credits_available)
            self.report({'ERROR'}, f"Not enough credits: need {credits_needed}, have {credits_available}")
        else:
            print(f"[NANO BANANA] ERROR: Beta server ({exc.status_code}): {exc.message}")
            self.report({'ERROR'}, f"Beta server: {exc.message}")

    def _handle_generic_render_error(self, exc, result, result_closed: bool) -> None:
        if not result_closed:
            self.end_result(result, cancel=True)
        print(f"[NANO BANANA] ERROR: {type(exc).__name__}: {exc}")
        if type(exc).__name__ == "GeminiAPIError":
            self.report({'ERROR'}, f"Google API Error: {str(exc)}")
        else:
            self.report({'ERROR'}, f"AI generation failed: {str(exc)}")

    def _execute_api_worker(self, scene, props, cfg: dict, result, render_start: float):
        from . import beta_api

        worker_state: dict = {"done": False, "image_data": None, "generation_id": 0, "new_balance": None, "error": None}
        worker_thread = threading.Thread(
            target=_run_nano_banana_worker_thread,
            args=(worker_state, cfg, props.prompt),
            daemon=True,
        )
        worker_thread.start()

        result_closed = False
        succeeded = False
        try:
            if not self._poll_worker_until_done(worker_state, result, render_start, cfg["status_label"]):
                result_closed = True
                return None, False

            if worker_state["error"] is not None:
                render_overlay.stop_overlay()
                self.end_result(result, cancel=True)
                result_closed = True
                raise worker_state["error"]

            image_data = worker_state["image_data"]
            if image_data and len(image_data) >= 100 and not self.test_break():
                succeeded = True
                render_overlay.hold_before_frame()
                render_overlay.prepare_after_frame_bytes(image_data)
            _notify_beta_balance_update(scene, worker_state, cfg["is_direct_key"])
            return image_data, True

        except beta_api.BetaAPIError as e:
            self._handle_beta_api_error(e, result, result_closed)
            return None, False
        except Exception as e:
            self._handle_generic_render_error(e, result, result_closed)
            return None, False
        finally:
            if not succeeded:
                render_overlay.stop_overlay()
            _cleanup_render_temp_files(cfg["reference_path"])

    def render(self, depsgraph):
        """
        Called by Blender after BananaOTRender pre-captured the viewport.
        Reads the stored capture, calls Gemini API, writes result into F12 viewer.
        """
        render_start = time.time()
        scene = depsgraph.scene
        props = getattr(scene, 'gemini_render', None)

        if self.is_preview:
            return  # Nano Banana does not support rendering material preview spheres
        if not props:
            self.report({'ERROR'}, "Nano Banana properties not found")
            return
        if self.is_animation:
            self._abort_animation_render(scene)
        if not _has_ready_pre_capture('NANO_BANANA'):
            self._schedule_fallback_ai_render(scene)
            return

        cfg = self._prepare_render_config(scene, props)
        result = self.begin_result(0, 0, cfg["render_w"], cfg["render_h"])
        self.update_stats("", cfg["status_label"])
        self._upload_crisp_preview(result, cfg["depth_path"], cfg["render_w"], cfg["render_h"], scene)

        image_data, should_continue = self._execute_api_worker(scene, props, cfg, result, render_start)
        if not should_continue:
            return

        if self.test_break():
            render_overlay.stop_overlay()
            self.end_result(result, cancel=True)
            return

        if not image_data or len(image_data) < 100:
            render_overlay.stop_overlay()
            self.end_result(result, cancel=True)
            img_size = len(image_data) if image_data else 0
            self.report({'ERROR'}, f"AI returned empty or invalid image ({img_size} bytes)")
            return

        self.update_stats("", "Finalizing AI result...")
        self._write_image_to_render_buffer(
            image_data, cfg["render_w"], cfg["render_h"], existing_result=result, scene=scene
        )

        elapsed = time.time() - render_start
        self.update_progress(1.0)
        self.update_stats("", cfg["status_label"])

        from . import threading_utils
        threading_utils.execute_in_main_thread(
            lambda: _finalize_render_in_main_thread(image_data, props.prompt, scene, elapsed)
        )

    def _write_image_to_render_buffer(
        self, image_data: bytes, render_w: int, render_h: int, existing_result=None, scene=None
    ):
        """Write display-ready sRGB PNG bytes into Blender's linear F12 render buffer matching active Color Management."""
        result = existing_result if existing_result is not None else self.begin_result(0, 0, render_w, render_h)
        try:
            rgba_linear = _decode_image_bytes_to_linear_rgba(image_data, render_w, render_h, scene=scene)
            result.layers[0].passes["Combined"].rect.foreach_set(rgba_linear)
            self.end_result(result)
        except Exception as e:
            print(f"[NANO BANANA] Render buffer write failed: {e}")
            try:
                self.end_result(result)
            except Exception as fallback_error:
                print(f"[NANO BANANA] Render buffer end fallback failed: {fallback_error}")


_ocio_cache: dict = {"config": None, "processors": {}}


def _get_ocio_inverse_processor(display: str, view: str, look: str):
    """Build and cache Blender's exact inverse DisplayViewTransform CPU processor (AgX/Filmic/Standard + Look)."""
    key = (display, view, look)
    if key in _ocio_cache["processors"]:
        return _ocio_cache["processors"][key]

    import PyOpenColorIO as ocio

    cfg = _ocio_cache["config"]
    if cfg is None:
        cfg_path = os.path.join(bpy.utils.resource_path("LOCAL"), "datafiles", "colormanagement", "config.ocio")
        cfg = ocio.Config.CreateFromFile(cfg_path) if os.path.isfile(cfg_path) else ocio.GetCurrentConfig()
        _ocio_cache["config"] = cfg

    dvt = ocio.DisplayViewTransform(
        src="scene_linear",
        display=display,
        view=view,
        direction=ocio.TRANSFORM_DIR_INVERSE,
    )
    vp = ocio.LegacyViewingPipeline()
    vp.setDisplayViewTransform(dvt)
    if look:
        vp.setLooksOverrideEnabled(True)
        vp.setLooksOverride(look)

    proc = vp.getProcessor(cfg, cfg.getCurrentContext()).getDefaultCPUProcessor()
    _ocio_cache["processors"][key] = proc
    return proc


def _srgb_to_linear_rgb(rgb):
    """Exact IEC 61966-2-1 sRGB -> scene-linear conversion (fallback when OCIO is unavailable)."""
    import numpy as np

    c = np.clip(rgb, 0.0, 1.0)
    return np.where(c <= 0.04045, c / 12.92, np.power((c + 0.055) / 1.055, 2.4)).astype(np.float32, copy=False)


def _display_srgb_to_scene_linear(rgb, scene=None):
    """Invert Blender's active Display/View/Look/Exposure/Gamma so Render Result matches AI PNG 1:1."""
    import numpy as np

    c = np.ascontiguousarray(np.clip(rgb, 0.0, 1.0), dtype=np.float32)
    if scene is not None:
        try:
            disp = str(scene.display_settings.display_device or "sRGB")
            view = str(scene.view_settings.view_transform or "Standard")
            raw_look = str(scene.view_settings.look or "")
            look = "" if raw_look in ("", "None") else raw_look
            exposure = float(getattr(scene.view_settings, "exposure", 0.0) or 0.0)
            gamma = float(getattr(scene.view_settings, "gamma", 1.0) or 1.0)

            work = np.power(c, gamma).astype(np.float32) if abs(gamma - 1.0) > 1e-4 else c.copy()
            proc = _get_ocio_inverse_processor(disp, view, look)
            orig_shape = work.shape
            flat_rgb = np.ascontiguousarray(work.reshape((-1, 3)), dtype=np.float32)
            proc.applyRGB(flat_rgb)
            work = flat_rgb.reshape(orig_shape)

            if abs(exposure) > 1e-4:
                work *= float(2.0 ** (-exposure))
            work = np.nan_to_num(work, nan=0.0, posinf=64.0, neginf=-2.0)
            return np.clip(work, -2.0, 64.0).astype(np.float32, copy=False)
        except Exception as exc:
            print(f"[NANO BANANA] OCIO inverse transform fallback to sRGB: {exc}")

    return _srgb_to_linear_rgb(c)


def _decode_with_pillow(image_data: bytes, render_w: int, render_h: int, scene=None):
    import numpy as np
    try:
        from PIL import Image
        from io import BytesIO

        with Image.open(BytesIO(image_data)) as raw:
            if raw.mode in ("I", "I;16", "I;16B", "I;16L", "I;16N"):
                im = raw.point(lambda x: x * (1.0 / 256.0), "L").convert("RGBA")
            else:
                im = raw.convert("RGBA")
            if im.size != (render_w, render_h):
                im = im.resize((render_w, render_h), Image.Resampling.LANCZOS)
            # Flip vertically for Blender bottom-to-top pixel order
            arr = np.asarray(im, dtype=np.float32)[::-1].copy() / 255.0
            arr[:, :, :3] = _display_srgb_to_scene_linear(arr[:, :, :3], scene=scene)
            if float(arr[:, :, 3].min()) < 0.999:
                arr[:, :, :3] *= arr[:, :, 3:4]
            return arr.ravel()
    except Exception:
        return None


def _convert_blender_pixels_to_linear_rgba(arr, pixel_count: int, channels: int, scene=None):
    import numpy as np

    rgba = np.ones((pixel_count, 4), dtype=np.float32)
    if channels >= 3:
        rgba[:, :3] = _display_srgb_to_scene_linear(arr[:, :3], scene=scene)
        if channels >= 4:
            rgba[:, 3] = np.clip(arr[:, 3], 0.0, 1.0)
            if float(rgba[:, 3].min()) < 0.999:
                rgba[:, :3] *= rgba[:, 3:4]
    else:
        grey_rgb = np.repeat(arr[:, 0:1], 3, axis=1)
        rgba[:, :3] = _display_srgb_to_scene_linear(grey_rgb, scene=scene)
    return rgba.ravel()


def _cleanup_temp_blender_image(temp_image, temp_path) -> None:
    if temp_image and temp_image.name in bpy.data.images:
        bpy.data.images.remove(temp_image)
    if temp_path:
        try:
            os.unlink(temp_path)
        except OSError:
            pass


def _decode_with_blender_image(image_data: bytes, render_w: int, render_h: int, scene=None):
    from array import array
    import numpy as np

    temp_path = None
    temp_image = None
    try:
        with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as file:
            file.write(image_data)
            temp_path = file.name

        temp_image = bpy.data.images.load(temp_path, check_existing=False)
        if tuple(temp_image.size) != (render_w, render_h):
            temp_image.scale(render_w, render_h)

        pixel_count = render_w * render_h
        channels = max(1, int(temp_image.channels))
        source = array('f', [0.0]) * (pixel_count * channels)
        temp_image.pixels.foreach_get(source)

        arr = np.frombuffer(source, dtype=np.float32).reshape((pixel_count, channels))
        return _convert_blender_pixels_to_linear_rgba(arr, pixel_count, channels, scene=scene)
    finally:
        _cleanup_temp_blender_image(temp_image, temp_path)


def _decode_image_bytes_to_linear_rgba(image_data: bytes, render_w: int, render_h: int, scene=None):
    """Decode sRGB PNG/JPG bytes into a flat float32 scene-linear premultiplied RGBA buffer for Blender Combined.rect."""
    # Fast path: Pillow (zero bpy.data.images lock overhead)
    decoded = _decode_with_pillow(image_data, render_w, render_h, scene=scene)
    if decoded is not None:
        return decoded
    # Fallback: bpy.data.images.load
    return _decode_with_blender_image(image_data, render_w, render_h, scene=scene)


def _normalize_video_aspect_ratio(value: str) -> str:
    return value if value in {"16:9", "9:16"} else "16:9"


def _aspect_ratio_value(aspect_ratio: str) -> float:
    aspect_ratio = _normalize_video_aspect_ratio(aspect_ratio)
    width, height = aspect_ratio.split(":", 1)
    return float(width) / float(height)


def apply_omni_camera_aspect(scene, aspect_ratio: str) -> str:
    aspect_ratio = _normalize_video_aspect_ratio(aspect_ratio)
    render = scene.render
    if aspect_ratio == "9:16":
        render.resolution_x = 720
        render.resolution_y = 1280
    else:
        render.resolution_x = 1280
        render.resolution_y = 720
    render.pixel_aspect_x = 1.0
    render.pixel_aspect_y = 1.0
    return aspect_ratio


def _set_omni_status(scene, status: str, job_id: int = 0, output_url: str = None):
    def _update():
        if hasattr(scene, "gemini_render"):
            scene.gemini_render.omni_status = status
            if job_id:
                scene.gemini_render.omni_last_job_id = job_id
            if output_url is not None:
                scene.gemini_render.omni_output_url = output_url
        return None

    try:
        from . import threading_utils
        threading_utils.execute_in_main_thread(_update)
    except Exception:
        _update()


def _format_video_job_status(job: dict) -> str:
    status = str(job.get("status") or "unknown")
    if status == "succeeded":
        return "Omni video ready"
    if status == "failed":
        return f"Omni failed: {job.get('error') or 'unknown error'}"
    credit_count = job.get("reserved_credits") or job.get("credit_cost") or 0
    return f"Omni {status} ({credit_count} credits)"


def _tag_all_areas_redraw() -> None:
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            area.tag_redraw()


def _handle_omni_succeeded_job(scene, scene_name: str, job_id: int, output_url: str, history_item) -> None:
    try:
        from .video_director import load_video_result_to_sequencer
        path = load_video_result_to_sequencer(
            output_url,
            job_id,
            "Nanode Omni",
            scene_name=scene_name,
        )
        if history_item:
            history_item.filepath = path
        _set_omni_status(
            scene,
            f"Omni video loaded in Blender: {os.path.basename(path)}",
            job_id,
            "",
        )
    except Exception as exc:
        _set_omni_status(scene, f"Omni ready, load failed: {exc}", job_id, output_url)


def _apply_omni_job_poll_response(scene, scene_name: str, job_id: int, response: dict) -> str:
    from .video_director import record_video_job

    job = response.get("job", response)
    history_item = record_video_job(scene, job, source="OMNI_ENGINE")
    status = str(job.get("status") or "unknown")
    output_url = job.get("output_url") or ""
    if status == "succeeded" and output_url:
        _handle_omni_succeeded_job(scene, scene_name, job_id, output_url, history_item)
    else:
        _set_omni_status(scene, _format_video_job_status(job), job_id, output_url)
    if "balance" in response and hasattr(scene, "gemini_render"):
        scene.gemini_render.beta_balance = int(response.get("balance") or 0)
    return status


def _poll_omni_job_once(scene_name: str, job_id: int, generation: int):
    if generation != _omni_runtime_generation:
        _omni_polling_job_ids.discard(job_id)
        return None
    try:
        from . import beta_api

        scene = bpy.data.scenes.get(scene_name)
        if not scene:
            _omni_polling_job_ids.discard(job_id)
            return None
        response = beta_api.get_video_job(job_id)
        status = _apply_omni_job_poll_response(scene, scene_name, job_id, response)
        _tag_all_areas_redraw()

        if status in {"succeeded", "failed"}:
            _omni_polling_job_ids.discard(job_id)
            return None
        return 10.0
    except Exception as exc:
        scene = bpy.data.scenes.get(scene_name)
        if scene:
            _set_omni_status(scene, f"Omni polling failed: {exc}", job_id)
        _omni_polling_job_ids.discard(job_id)
        return None


def _schedule_omni_job_poll(scene_name: str, job_id: int):
    job_id = int(job_id or 0)
    if job_id <= 0 or job_id in _omni_polling_job_ids:
        return
    generation = _omni_runtime_generation
    _omni_polling_job_ids.add(job_id)

    def _poll():
        return _poll_omni_job_once(scene_name, job_id, generation)

    bpy.app.timers.register(_poll, first_interval=5.0)


def _capture_dimensions(scene, base_res: int = 1024, aspect_ratio: str = "") -> tuple[int, int]:
    render = scene.render
    if aspect_ratio:
        aspect = _aspect_ratio_value(aspect_ratio)
    elif render.resolution_y > 0:
        aspect = render.resolution_x / render.resolution_y
    else:
        aspect = 1.0
    if aspect >= 1.0:
        return base_res, max(1, int(base_res / aspect))
    return max(1, int(base_res * aspect)), base_res


def _even_dimension(value: int) -> int:
    value = max(2, int(value))
    return value if value % 2 == 0 else value - 1


def _capture_video_dimensions(scene, base_height: int = 720, aspect_ratio: str = "") -> tuple[int, int]:
    render = scene.render
    if aspect_ratio:
        aspect = _aspect_ratio_value(aspect_ratio)
    elif render.resolution_y > 0:
        aspect = render.resolution_x / render.resolution_y
    else:
        aspect = 16 / 9
    if aspect >= 1.0:
        return _even_dimension(round(base_height * aspect)), _even_dimension(base_height)
    return _even_dimension(base_height), _even_dimension(round(base_height / aspect))


def _duration_frame_count(scene, duration_seconds: int) -> int:
    fps_base = getattr(scene.render, "fps_base", 1.0) or 1.0
    fps = float(getattr(scene.render, "fps", 24)) / float(fps_base)
    return max(1, int(round(float(duration_seconds) * fps)))


def _get_viewport_context(scene):
    from . import texture_pipeline as pipe

    override = pipe._get_viewport_context()
    if not override:
        raise RuntimeError("No 3D viewport available for Omni capture")
    override["scene"] = scene
    return override


def _store_omni_output_settings(scene) -> dict:
    render = scene.render
    settings = render.image_settings
    ffmpeg = render.ffmpeg
    return {
        "media_type": getattr(settings, "media_type", "IMAGE"),
        "file_format": settings.file_format,
        "color_mode": settings.color_mode,
        "color_depth": settings.color_depth,
        "ffmpeg_format": ffmpeg.format,
        "ffmpeg_codec": ffmpeg.codec,
        "constant_rate_factor": ffmpeg.constant_rate_factor,
        "ffmpeg_preset": ffmpeg.ffmpeg_preset,
        "use_autosplit": ffmpeg.use_autosplit,
    }


def _restore_omni_output_settings(scene, settings_snapshot: dict):
    render = scene.render
    settings = render.image_settings
    if hasattr(settings, "media_type"):
        try:
            settings.media_type = settings_snapshot.get("media_type", "IMAGE")
        except TypeError:
            pass

    for attr in ("file_format", "color_mode", "color_depth"):
        value = settings_snapshot.get(attr)
        if value is None:
            continue
        try:
            setattr(settings, attr, value)
        except TypeError:
            pass

    ffmpeg = render.ffmpeg
    for attr, key in (
        ("format", "ffmpeg_format"),
        ("codec", "ffmpeg_codec"),
        ("constant_rate_factor", "constant_rate_factor"),
        ("ffmpeg_preset", "ffmpeg_preset"),
        ("use_autosplit", "use_autosplit"),
    ):
        value = settings_snapshot.get(key)
        if value is None:
            continue
        try:
            setattr(ffmpeg, attr, value)
        except TypeError:
            pass


def _store_viewport_state(space_data):
    overlay = space_data.overlay
    return {
        "shading_type": space_data.shading.type,
        "light": getattr(space_data.shading, "light", None),
        "show_cavity": getattr(space_data.shading, "show_cavity", None),
        "cavity_type": getattr(space_data.shading, "cavity_type", None),
        "cavity_ridge_factor": getattr(space_data.shading, "cavity_ridge_factor", None),
        "cavity_valley_factor": getattr(space_data.shading, "cavity_valley_factor", None),
        "use_scene_lights": getattr(space_data.shading, "use_scene_lights", None),
        "use_scene_world": getattr(space_data.shading, "use_scene_world", None),
        "render_pass": getattr(space_data.shading, "render_pass", None),
        "show_overlays": getattr(overlay, "show_overlays", None),
        "show_gizmo": getattr(space_data, "show_gizmo", None),
        "show_gizmo_navigate": getattr(space_data, "show_gizmo_navigate", None),
        "view_perspective": space_data.region_3d.view_perspective if space_data.region_3d else None,
    }


def _restore_viewport_state(space_data, state):
    overlay = space_data.overlay
    for attr, key in (
        ("type", "shading_type"),
        ("light", "light"),
        ("show_cavity", "show_cavity"),
        ("cavity_type", "cavity_type"),
        ("cavity_ridge_factor", "cavity_ridge_factor"),
        ("cavity_valley_factor", "cavity_valley_factor"),
        ("use_scene_lights", "use_scene_lights"),
        ("use_scene_world", "use_scene_world"),
        ("render_pass", "render_pass"),
    ):
        value = state.get(key)
        if value is not None and hasattr(space_data.shading, attr):
            try:
                setattr(space_data.shading, attr, value)
            except Exception:
                pass
    if state.get("show_overlays") is not None and hasattr(overlay, "show_overlays"):
        overlay.show_overlays = state["show_overlays"]
    if state.get("show_gizmo") is not None and hasattr(space_data, "show_gizmo"):
        space_data.show_gizmo = state["show_gizmo"]
    if state.get("show_gizmo_navigate") is not None and hasattr(space_data, "show_gizmo_navigate"):
        space_data.show_gizmo_navigate = state["show_gizmo_navigate"]
    if state.get("view_perspective") is not None and space_data.region_3d:
        space_data.region_3d.view_perspective = state["view_perspective"]


def _set_existing_attrs(target, attr_values) -> None:
    for attr, value in attr_values:
        if hasattr(target, attr):
            setattr(target, attr, value)


def _configure_omni_viewport(space_data, source_mode: str):
    if source_mode == 'WORKBENCH':
        space_data.shading.type = 'SOLID'
        _set_existing_attrs(
            space_data.shading,
            (
                ("light", 'MATCAP'),
                ("show_cavity", True),
                ("cavity_type", 'WORLD'),
                ("cavity_ridge_factor", 2.5),
                ("cavity_valley_factor", 1.0),
            ),
        )
    else:
        space_data.shading.type = 'MATERIAL'
        _set_existing_attrs(
            space_data.shading,
            (
                ("use_scene_lights", True),
                ("use_scene_world", True),
                ("render_pass", 'COMBINED'),
            ),
        )

    _set_existing_attrs(space_data.overlay, (("show_overlays", False),))
    _set_existing_attrs(
        space_data,
        (
            ("show_gizmo", False),
            ("show_gizmo_navigate", False),
        ),
    )
    if space_data.region_3d:
        space_data.region_3d.view_perspective = 'CAMERA'


def _configure_omni_scene(scene, source_mode: str, width: int, height: int, output_path: str):
    from . import texture_pipeline as pipe

    render = scene.render
    settings = render.image_settings
    if hasattr(settings, "media_type"):
        settings.media_type = 'IMAGE'

    if source_mode == 'WORKBENCH':
        pipe.setup_flat_render(scene, max(width, height))
    else:
        for engine in ('BLENDER_EEVEE_NEXT', 'BLENDER_EEVEE'):
            try:
                scene.render.engine = engine
                break
            except TypeError:
                continue

    render.resolution_x = width
    render.resolution_y = height
    render.resolution_percentage = 100
    render.filepath = output_path
    settings.file_format = 'PNG'
    settings.color_mode = 'RGB'
    settings.color_depth = '8'


def _configure_omni_video_scene(scene, source_mode: str, width: int, height: int, output_path: str):
    _configure_omni_scene(scene, source_mode, width, height, output_path)

    settings = scene.render.image_settings
    if hasattr(settings, "media_type"):
        settings.media_type = 'VIDEO'
    else:
        settings.file_format = 'FFMPEG'
    settings.color_mode = 'RGB'

    ffmpeg = scene.render.ffmpeg
    ffmpeg.format = 'MPEG4'
    ffmpeg.codec = 'H264'
    ffmpeg.constant_rate_factor = 'MEDIUM'
    ffmpeg.ffmpeg_preset = 'GOOD'
    ffmpeg.use_autosplit = False


def _capture_omni_still(scene, source_mode: str, aspect_ratio: str) -> dict:
    from . import texture_pipeline as pipe

    temp_dir = tempfile.mkdtemp(prefix="nanode_omni_frame_")
    output_path = os.path.join(temp_dir, "source.png")
    width, height = _capture_dimensions(scene, aspect_ratio=aspect_ratio)
    snap = pipe._store_render_settings(scene)
    output_snap = _store_omni_output_settings(scene)
    override = _get_viewport_context(scene)
    space_data = override["space_data"]
    viewport_state = _store_viewport_state(space_data)

    try:
        _configure_omni_scene(scene, source_mode, width, height, output_path)
        _configure_omni_viewport(space_data, source_mode)
        with bpy.context.temp_override(**override):
            bpy.ops.render.opengl(write_still=True)
        if not os.path.exists(output_path):
            raise RuntimeError("Omni source frame was not created")
        return {
            "path": output_path,
            "reference_paths": [],
            "media_type": "image",
            "source_mode": source_mode,
            "input_mode": "FRAME",
            "temp_dir": temp_dir,
        }
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    finally:
        _restore_viewport_state(space_data, viewport_state)
        _restore_omni_output_settings(scene, output_snap)
        pipe._restore_render_settings(scene, snap)


def _find_video_output(temp_dir: str, output_path: str) -> str:
    if os.path.exists(output_path):
        return output_path
    for name in os.listdir(temp_dir):
        if name.lower().endswith((".mp4", ".mov", ".mkv")):
            return os.path.join(temp_dir, name)
    raise RuntimeError("Omni source video was not created")


def _persist_omni_source_video(source_path: str) -> str:
    output_dir = os.path.join(tempfile.gettempdir(), "nanode_blender", "omni_captures")
    os.makedirs(output_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    _, ext = os.path.splitext(source_path)
    if not ext:
        ext = ".mp4"
    output_path = os.path.join(output_dir, f"nanode_omni_source_{stamp}{ext.lower()}")
    shutil.copy2(source_path, output_path)
    return output_path


def _persist_omni_result(video_bytes: bytes) -> str:
    output_dir = os.path.join(tempfile.gettempdir(), "nanode_blender", "videos")
    os.makedirs(output_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    output_path = os.path.join(output_dir, f"nanode_omni_personal_{stamp}.mp4")
    with open(output_path, "wb") as output_file:
        output_file.write(video_bytes)
    return output_path


def _schedule_local_omni_result(
    scene_name: str,
    video_path: str,
    interaction_id: str,
    history_job: dict,
) -> None:
    def _load_result():
        scene = bpy.data.scenes.get(scene_name)
        if scene:
            try:
                from .video_director import load_video_path_to_sequencer, record_video_job

                load_video_path_to_sequencer(video_path, int(history_job["id"]), "Omni Personal", scene_name)
                record_video_job(scene, history_job, source="OMNI_ENGINE", filepath=video_path)
                suffix = f" ({interaction_id})" if interaction_id else ""
                _set_omni_status(scene, f"Omni video loaded in Blender{suffix}")
            except Exception as exc:
                _set_omni_status(scene, f"Omni video ready, load failed: {exc}")
        return None

    bpy.app.timers.register(_load_result, first_interval=0.2)


def _capture_omni_video(scene, source_mode: str, duration_seconds: int, aspect_ratio: str) -> dict:
    from . import texture_pipeline as pipe

    temp_dir = tempfile.mkdtemp(prefix="nanode_omni_video_")
    output_path = os.path.join(temp_dir, "source.mp4")
    width, height = _capture_video_dimensions(scene, aspect_ratio=aspect_ratio)
    snap = pipe._store_render_settings(scene)
    output_snap = _store_omni_output_settings(scene)
    frame_current = scene.frame_current
    frame_start = scene.frame_start
    frame_end = scene.frame_end
    override = _get_viewport_context(scene)
    space_data = override["space_data"]
    viewport_state = _store_viewport_state(space_data)

    try:
        _configure_omni_video_scene(scene, source_mode, width, height, output_path)
        _configure_omni_viewport(space_data, source_mode)

        frame_count = _duration_frame_count(scene, duration_seconds)
        scene.frame_start = frame_current
        scene.frame_end = frame_current + frame_count - 1

        with bpy.context.temp_override(**override):
            bpy.ops.render.opengl(animation=True)

        source_path = _find_video_output(temp_dir, output_path)
        debug_path = ""
        try:
            debug_path = _persist_omni_source_video(source_path)
            print(f"[NANODE OMNI] Source video saved for inspection: {debug_path}")
        except Exception as exc:
            print(f"[NANODE OMNI] Could not save inspection copy: {exc}")

        return {
            "path": source_path,
            "debug_path": debug_path,
            "reference_paths": [],
            "media_type": "video",
            "source_mode": source_mode,
            "input_mode": "VIDEO_EDIT",
            "temp_dir": temp_dir,
        }
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    finally:
        _restore_viewport_state(space_data, viewport_state)
        scene.frame_start = frame_start
        scene.frame_end = frame_end
        scene.frame_set(frame_current)
        _restore_omni_output_settings(scene, output_snap)
        pipe._restore_render_settings(scene, snap)


def _capture_omni_timeline_frames(
    scene,
    source_mode: str,
    duration_seconds: int,
    aspect_ratio: str,
) -> dict:
    from . import texture_pipeline as pipe

    temp_dir = tempfile.mkdtemp(prefix="nanode_omni_frames_")
    width, height = _capture_dimensions(scene, aspect_ratio=aspect_ratio)
    snap = pipe._store_render_settings(scene)
    output_snap = _store_omni_output_settings(scene)
    original_frame = scene.frame_current
    override = _get_viewport_context(scene)
    space_data = override["space_data"]
    viewport_state = _store_viewport_state(space_data)

    start_frame = original_frame
    if start_frame >= scene.frame_end:
        start_frame = scene.frame_start
    duration_end = start_frame + _duration_frame_count(scene, duration_seconds) - 1
    end_frame = max(start_frame, min(scene.frame_end, duration_end))
    middle_frame = int(round((start_frame + end_frame) / 2))
    sample_frames = (start_frame, middle_frame, end_frame)
    paths = []

    try:
        first_output = os.path.join(temp_dir, "frame_01.png")
        _configure_omni_scene(scene, source_mode, width, height, first_output)
        _configure_omni_viewport(space_data, source_mode)

        with bpy.context.temp_override(**override):
            for index, frame in enumerate(sample_frames, start=1):
                output_path = os.path.join(temp_dir, f"frame_{index:02d}.png")
                scene.frame_set(frame)
                scene.render.filepath = output_path
                bpy.ops.render.opengl(write_still=True)
                if not os.path.isfile(output_path):
                    raise RuntimeError(f"Omni guide frame {index} was not created")
                paths.append(output_path)

        return {
            "path": paths[0],
            "reference_paths": paths[1:],
            "media_type": "image_sequence",
            "source_mode": source_mode,
            "input_mode": "TIMELINE_FRAMES",
            "temp_dir": temp_dir,
        }
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    finally:
        _restore_viewport_state(space_data, viewport_state)
        scene.frame_set(original_frame)
        _restore_omni_output_settings(scene, output_snap)
        pipe._restore_render_settings(scene, snap)


def _prepare_omni_capture(scene, props) -> dict:
    source_mode = getattr(props, "omni_render_mode", "WORKBENCH")
    input_mode = getattr(props, "omni_input_mode", "TIMELINE_FRAMES")
    duration = int(getattr(props, "omni_duration", "") or "10")
    aspect_ratio = _normalize_video_aspect_ratio(getattr(props, "omni_aspect_ratio", "16:9"))
    apply_omni_camera_aspect(scene, aspect_ratio)
    reused_source = bpy.path.abspath(getattr(props, "omni_source_video_override", "") or "")

    if reused_source:
        if not os.path.isfile(reused_source):
            raise RuntimeError("Reused Omni motion guide is missing; clear it or choose another history item")
        capture = {
            "path": reused_source,
            "debug_path": reused_source,
            "reference_paths": [],
            "media_type": "video",
            "source_mode": source_mode,
            "input_mode": "VIDEO_EDIT",
            "temp_dir": tempfile.mkdtemp(prefix="nanode_omni_reuse_"),
        }
    elif input_mode == 'VIDEO_EDIT' and scene.frame_end > scene.frame_start:
        capture = _capture_omni_video(scene, source_mode, duration, aspect_ratio)
    elif input_mode == 'TIMELINE_FRAMES' and scene.frame_end > scene.frame_start:
        capture = _capture_omni_timeline_frames(scene, source_mode, duration, aspect_ratio)
    else:
        capture = _capture_omni_still(scene, source_mode, aspect_ratio)

    if props.use_style_reference and props.style_reference_image:
        from .video_director import _export_image

        references = list(capture.get("reference_paths") or [])
        capture["style_reference_index"] = len(references)
        references.append(
            _export_image(
                props.style_reference_image,
                capture["temp_dir"],
                "omni_style_reference.png",
            )
        )
        capture["reference_paths"] = references
    return capture


def _build_omni_prompt(
    user_prompt: str,
    media_type: str,
    style_reference_index: int | None = None,
) -> str:
    style_brief = (user_prompt or "").strip()
    style_brief = re.sub(r"\b[Ss]hots\b", "views", style_brief)
    style_brief = re.sub(r"\b[Ss]hot\b", "view", style_brief)
    if not style_brief:
        style_brief = "polished cinematic 3D render"

    subject_lock = (
        "Treat every foreground character and primary subject as identity-locked. "
        "Preserve the exact face, body proportions, hairstyle, clothing, footwear, accessories, "
        "held objects, colors, silhouette, and visible construction from the source. "
        "Do not add, remove, replace, or redesign any character detail, including capes, coats, "
        "armor, jewelry, bags, hats, or props. Improve only the rendering of existing details. "
        "Background lighting and non-subject environment detail may be enriched, but new background "
        "elements must not touch, cover, alter, or visually merge with a foreground subject. "
    )

    style_directive = ""
    image_number = 0
    if style_reference_index is not None:
        image_number = style_reference_index + (1 if media_type == "video" else 2)
        style_directive = (
            f"[# References <IMAGE_REF_{style_reference_index}>@Image{image_number}] "
        )

    if media_type == "video":
        base_prompt = (
            f"{style_directive}"
            "Re-render this rough 3D animation as a finished 3D render. "
            "Keep the same camera, timing, objects, positions, scale, silhouettes, and scene layout. "
            "Improve lighting, materials, textures, shading, color grading, and render quality. "
            f"{subject_lock}"
            "Keep everything else the same. "
            f"Requested result: {style_brief}"
        )
        source_label = "the rough source animation"
        preserve_fields = [
            "duration",
            "timing",
            "camera_path",
            "object_motion",
            "object_identity",
            "character_identity",
            "face",
            "body_proportions",
            "wardrobe",
            "accessories",
            "object_positions",
            "geometry",
            "composition",
            "framing",
        ]
    elif media_type == "image_sequence":
        base_prompt = (
            "[# Sources <FIRST_FRAME>@Image1] "
            "[# References <IMAGE_REF_0>@Image2 <IMAGE_REF_1>@Image3] "
            f"{style_directive}"
            "Create a single continuous finished 3D animation from these rough 3D guide frames. "
            "Use Image1 as the starting frame. Images 2 and 3 are chronological motion, pose, and camera guides. "
            "Preserve the same geometry, object identity, camera path, composition, timing, scale, and silhouettes. "
            "Replace viewport shading with finished lighting, materials, textures, shadows, reflections, and color grading. "
            f"{subject_lock}"
            "No scene cuts. Keep everything else the same. "
            f"Requested result: {style_brief}"
        )
        source_label = "the chronological Blender guide frames"
        preserve_fields = [
            "timing",
            "camera_path",
            "pose_progression",
            "object_identity",
            "character_identity",
            "face",
            "body_proportions",
            "wardrobe",
            "accessories",
            "geometry",
            "composition",
            "scale",
            "silhouettes",
        ]
    else:
        base_prompt = (
            f"{style_directive}"
            "<FIRST_FRAME> Create a single continuous finished 3D animation from this rough 3D guide frame. "
            "Use this image as the starting frame. Preserve the same camera framing, geometry, objects, scale, silhouettes, and layout. "
            "Add natural motion described by the user and finished lighting, materials, textures, shadows, reflections, and color grading. "
            f"{subject_lock}"
            "No scene cuts. Keep everything else the same. "
            f"Requested result: {style_brief}"
        )
        source_label = "the rough Blender guide frame"
        preserve_fields = [
            "camera_framing",
            "object_identity",
            "character_identity",
            "face",
            "body_proportions",
            "wardrobe",
            "accessories",
            "object_positions",
            "geometry",
            "composition",
            "scale",
            "silhouettes",
            "scene_layout",
        ]

    if style_reference_index is None:
        return base_prompt
    from . import gemini_api

    return gemini_api.append_style_reference_policy(
        base_prompt,
        reference_label=f"Image{image_number}",
        source_label=source_label,
        preserve_fields=preserve_fields,
    )


def _cleanup_capture():
    temp_dir = _pre_capture.get("temp_dir")
    if temp_dir:
        shutil.rmtree(temp_dir, ignore_errors=True)
    _pre_capture['path'] = None
    _pre_capture['ready'] = False
    _pre_capture['engine'] = None
    _pre_capture['reference_paths'] = []
    _pre_capture['style_reference_index'] = None
    _pre_capture['temp_dir'] = None
    _pre_capture['debug_path'] = None
    _pre_capture['request_id'] = None


def reset_runtime_state():
    global _omni_runtime_generation, _omni_autotrigger_pending
    _omni_runtime_generation += 1
    _omni_polling_job_ids.clear()
    _omni_autotrigger_pending = False
    _finish_omni_submission(apply_cooldown=False)
    _cleanup_capture()
    render_overlay.stop_overlay()


def _trigger_omni_ai_render():
    global _omni_autotrigger_pending
    _omni_autotrigger_pending = False
    try:
        if not _omni_submission_active:
            bpy.ops.banana.ai_render()
    except Exception as e:
        print(f"[NANODE OMNI] Auto-trigger failed: {e}")
    return None


def _resolve_omni_task_and_duration(props, media_type: str, capture_path: str) -> tuple[str, int, bool]:
    duration = int(getattr(props, "omni_duration", "") or "10")
    if media_type == 'video':
        task = 'edit'
    elif media_type == 'image_sequence':
        task = 'auto'
    else:
        task = 'image_to_video'

    match_source_duration = media_type == 'video'
    if match_source_duration:
        try:
            from . import video_director

            duration = video_director._nearest_omni_duration(
                video_director._probe_video_duration_seconds(capture_path)
            )
        except Exception as exc:
            print(f"[NANODE OMNI] Could not detect source duration; using {duration}s for pricing: {exc}")
    return task, duration, match_source_duration


def _get_style_reference_name(props) -> str:
    if props.use_style_reference and props.style_reference_image:
        return props.style_reference_image.name
    return ""


def _build_omni_render_request(props) -> dict:
    capture_path = _pre_capture['path']
    media_type = _pre_capture.get('media_type', 'image')
    task, duration, match_source_duration = _resolve_omni_task_and_duration(props, media_type, capture_path)
    return {
        "capture_path": capture_path,
        "debug_path": _pre_capture.get('debug_path') or "",
        "reference_paths": list(_pre_capture.get('reference_paths') or []),
        "style_reference_index": _pre_capture.get('style_reference_index'),
        "media_type": media_type,
        "request_id": _pre_capture.get('request_id') or uuid.uuid4().hex,
        "duration": duration,
        "task": task,
        "match_source_duration": match_source_duration,
    }


def _populate_omni_model_params(req: dict, props) -> None:
    req["omni_prompt"] = _build_omni_prompt(props.prompt, req["media_type"], req["style_reference_index"])
    req["aspect_ratio"] = _normalize_video_aspect_ratio(getattr(props, "omni_aspect_ratio", "16:9"))
    raw_omni_model = getattr(props, "omni_model", DEFAULT_VIDEO_MODEL) or DEFAULT_VIDEO_MODEL
    req["omni_model"] = raw_omni_model if is_omni_model(raw_omni_model) else DEFAULT_VIDEO_MODEL


class NanodeOmniRenderEngine(bpy.types.RenderEngine):
    """Omni video engine that turns rough Blender motion into a Nanode video job."""
    bl_idname = 'NANODE_OMNI'
    bl_label = 'Omni Engine'
    bl_use_preview = False
    bl_use_shading_nodes_custom = False
    bl_use_eevee_viewport = True
    bl_use_gpu_context = False

    def _abort_omni_animation(self, scene):
        message = "Render Animation is disabled for Omni Engine. Use Render Omni Video once."
        live_scene = bpy.data.scenes.get(scene.name)
        if live_scene and hasattr(live_scene, "gemini_render"):
            live_scene.gemini_render.omni_status = message
        _cleanup_capture()
        _finish_omni_submission()
        self.report({'ERROR'}, message)
        raise RuntimeError(message)

    def _handle_missing_precapture(self, scene) -> None:
        global _omni_autotrigger_pending
        render_w = int(scene.render.resolution_x * scene.render.resolution_percentage / 100)
        render_h = int(scene.render.resolution_y * scene.render.resolution_percentage / 100)
        result = self.begin_result(0, 0, render_w, render_h)
        self.end_result(result)

        if _omni_autotrigger_pending or _omni_submission_active:
            return
        _omni_autotrigger_pending = True
        bpy.app.timers.register(_trigger_omni_ai_render, first_interval=0.5)

    def _run_direct_generation(self, scene, props, token: str, req: dict) -> None:
        from . import gemini_api

        self.update_stats("", "Generating Omni video with personal Google API...")
        _set_omni_status(scene, "Generating with personal Google API...", output_url="")
        is_video = req["media_type"] == 'video'
        video_bytes, interaction_id = gemini_api.generate_omni_video_direct(
            api_key=token,
            prompt=req["omni_prompt"],
            task=req["task"],
            duration_seconds=req["duration"],
            aspect_ratio=req["aspect_ratio"],
            input_image_path=None if is_video else req["capture_path"],
            reference_image_paths=req["reference_paths"],
            video_path=req["capture_path"] if is_video else None,
            match_source_duration=req["match_source_duration"],
            model=req["omni_model"],
        )
        output_path = _persist_omni_result(video_bytes)
        local_job = {
            "entry_id": f"local:{int(time.time() * 1000)}",
            "id": int(time.time()),
            "model": req["omni_model"],
            "task": req["task"],
            "status": "succeeded",
            "duration_seconds": req["duration"],
            "resolution": "720p",
            "aspect_ratio": req["aspect_ratio"],
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "user_prompt": props.prompt,
            "source_video_path": req["debug_path"],
            "style_reference_name": _get_style_reference_name(props),
        }
        _schedule_local_omni_result(scene.name, output_path, interaction_id, local_job)
        _set_omni_status(scene, "Omni video ready; loading preview...")
        self.update_stats("", "Omni video generated")

    def _run_server_generation(self, scene, props, req: dict) -> None:
        from . import beta_api
        from .video_director import record_video_job

        self.update_stats("", "Queueing Omni video job...")
        _set_omni_status(scene, "Queueing Omni video...", output_url="")
        is_video = req["media_type"] == 'video'
        response = beta_api.create_video_job(
            prompt=req["omni_prompt"],
            model=req["omni_model"],
            task=req["task"],
            duration_seconds=req["duration"],
            resolution="720p",
            aspect_ratio=req["aspect_ratio"],
            input_image_path=None if is_video else req["capture_path"],
            reference_image_paths=req["reference_paths"],
            video_path=req["capture_path"] if is_video else None,
            request_id=req["request_id"],
            match_source_duration=req["match_source_duration"],
        )
        job = response.get("job", response)
        job["user_prompt"] = props.prompt
        job["source_video_path"] = req["debug_path"]
        job["style_reference_name"] = _get_style_reference_name(props)
        job_id = int(job.get("id") or 0)
        credit_cost = int(job.get("credit_cost") or 0)
        status = f"Omni job queued ({credit_cost} credits)"
        if req["debug_path"]:
            status = f"{status}. Source saved: {req['debug_path']}"
        _set_omni_status(scene, status, job_id, job.get("output_url") or "")
        record_video_job(scene, job, source="OMNI_ENGINE")
        _schedule_omni_job_poll(scene.name, job_id)
        if "balance" in response:
            props.beta_balance = int(response.get("balance") or 0)
        self.update_stats("", f"Omni job #{job_id} queued")

    def _write_omni_preview_buffer(self, scene, capture_path: str, media_type: str) -> None:
        render_w = int(scene.render.resolution_x * scene.render.resolution_percentage / 100)
        render_h = int(scene.render.resolution_y * scene.render.resolution_percentage / 100)
        if media_type != 'video':
            with open(capture_path, "rb") as file:
                image_data = file.read()
            self._write_image_to_render_buffer(image_data, render_w, render_h, scene=scene)
        else:
            result = self.begin_result(0, 0, render_w, render_h)
            self.end_result(result)

    def _report_omni_beta_error(self, scene, exc) -> None:
        from . import beta_api

        message = LOGIN_EXPIRED_MSG if beta_api.is_invalid_token_error(exc) else f"Omni server error: {exc.message}"
        _set_omni_status(scene, message)
        self.report({'ERROR'}, message)

    def render(self, depsgraph):
        scene = depsgraph.scene
        props = getattr(scene, 'gemini_render', None)

        if self.is_preview:
            return
        if not props:
            self.report({'ERROR'}, "Nanode properties not found")
            return
        if self.is_animation:
            self._abort_omni_animation(scene)
        if not _has_ready_pre_capture('NANODE_OMNI'):
            self._handle_missing_precapture(scene)
            return

        req = _build_omni_render_request(props)

        from . import beta_api

        try:
            token, _ = _read_addon_beta_token()
            _populate_omni_model_params(req, props)

            if auth_utils.is_google_api_key(token):
                self._run_direct_generation(scene, props, token, req)
            else:
                self._run_server_generation(scene, props, req)

            self._write_omni_preview_buffer(scene, req["capture_path"], req["media_type"])
        except beta_api.BetaAPIError as exc:
            self._report_omni_beta_error(scene, exc)
        except Exception as exc:
            err_msg = f"Omni failed: {exc}"
            _set_omni_status(scene, err_msg)
            self.report({'ERROR'}, err_msg)
        finally:
            _cleanup_capture()
            _finish_omni_submission()

    def _write_image_to_render_buffer(self, image_data: bytes, render_w: int, render_h: int, scene=None):
        return NanoBananaRenderEngine._write_image_to_render_buffer(self, image_data, render_w, render_h, scene=scene)


def _load_result_image_datablock(image_data: bytes):
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as f:
            f.write(image_data)
            temp_path = f.name

        result_img_name = "Nano Banana Render"
        if result_img_name in bpy.data.images:
            bpy.data.images.remove(bpy.data.images[result_img_name])

        result_img = bpy.data.images.load(temp_path)
        result_img.name = result_img_name
        result_img.colorspace_settings.name = 'sRGB'
        if result_img.channels == 4 and hasattr(result_img, "alpha_mode"):
            result_img.alpha_mode = 'STRAIGHT'
        result_img.pack()
        return result_img_name
    except Exception as e:
        print(f"[NANO BANANA] Error loading AI result into Blender: {e}")
        return None
    finally:
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def _is_render_result_image(img) -> bool:
    if img is None:
        return False
    return getattr(img, 'type', '') == 'RENDER_RESULT' or getattr(img, 'name', '') == _RENDER_RESULT_NAME


def _swap_area_render_result_spaces(window, area, ai_img) -> None:
    for space in area.spaces:
        if space.type == 'IMAGE_EDITOR' and _is_render_result_image(getattr(space, 'image', None)):
            _swap_image_preserving_rect(window, area, space, ai_img)
            area.tag_redraw()


def _swap_render_result_editors_to_image(ai_img) -> None:
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == 'IMAGE_EDITOR':
                _swap_area_render_result_spaces(window, area, ai_img)


def _finalize_render_in_main_thread(image_data: bytes, prompt: str, scene, elapsed: float):
    """Helper executed in main thread to load image datablock and swap viewer with zero reveal lag."""
    def _deferred_save_history():
        try:
            _save_render_to_history(image_data, prompt, scene)
        except Exception as exc:
            print(f"[NANO BANANA] History save error: {exc}")

    loaded_name = _load_result_image_datablock(image_data)
    if loaded_name:
        _pre_capture['result_image'] = loaded_name

    if hasattr(scene, 'gemini_render'):
        scene.gemini_render.status_text = f"Done in {elapsed:.1f}s"
        scene.gemini_render.is_rendering = False

    result_img_name = _pre_capture.get('result_image')
    if result_img_name and result_img_name in bpy.data.images:
        ai_img = bpy.data.images[result_img_name]
        _swap_render_result_editors_to_image(ai_img)
        render_overlay.trigger_reveal_transition(
            target_image_names={ai_img.name, _RENDER_RESULT_NAME},
            match_render_result=True,
            on_complete=_deferred_save_history,
        )
    else:
        render_overlay.stop_overlay()
        _deferred_save_history()


def _save_render_to_history(image_data: bytes, user_prompt: str, scene):
    """Save render result to history with packed image data."""
    import tempfile
    import datetime

    if not user_prompt:
        return

    timestamp_str = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    permanent_name = f"AI_Result_{timestamp_str}"

    # Save to permanent location
    permanent_dir = os.path.join(tempfile.gettempdir(), "nano_banana_history")
    os.makedirs(permanent_dir, exist_ok=True)
    permanent_path = os.path.join(permanent_dir, f"{permanent_name}.png")

    with open(permanent_path, 'wb') as f:
        f.write(image_data)

    # Load and pack
    if permanent_name in bpy.data.images:
        bpy.data.images.remove(bpy.data.images[permanent_name])

    img = bpy.data.images.load(permanent_path)
    img.name = permanent_name
    if img.channels == 4 and hasattr(img, "alpha_mode"):
        img.alpha_mode = 'STRAIGHT'
    img.pack()
    img.use_fake_user = True
    print(f"[NANO BANANA] History image packed: {permanent_name}")

    # Add to history
    if hasattr(scene, 'gemini_render'):
        props = scene.gemini_render
        history_item = props.render_history.add()
        history_item.prompt = user_prompt
        history_item.image_name = permanent_name

        if props.use_style_reference and props.style_reference_image:
            history_item.style_reference_used = True
            history_item.style_reference_name = props.style_reference_image.name
        else:
            history_item.style_reference_used = False

        history_item.timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        history_item.thumbnail_name = ""

        while len(props.render_history) > 10:
            oldest = props.render_history[0]
            if oldest.image_name in bpy.data.images:
                bpy.data.images.remove(bpy.data.images[oldest.image_name])
            props.render_history.remove(0)

        print(f"[NANO BANANA] History saved: {permanent_name}, total: {len(props.render_history)}")


# --- Standard Blender Panels ---
# These are standard panels (Output, Scene, View Layer, etc.) that need
# our engine added to their COMPAT_ENGINES to appear when Nano Banana is selected.

def _is_compatible_standard_panel(panel, exclude_panels: set[str]) -> bool:
    if panel is None or not hasattr(panel, 'COMPAT_ENGINES') or not hasattr(panel, 'bl_context'):
        return False
    # Include panels from all standard Blender tabs EXCEPT the Render tab
    if getattr(panel, 'bl_context', '') == 'render':
        return False
    if getattr(panel, 'bl_idname', '') in exclude_panels:
        return False
    return 'BLENDER_EEVEE' in panel.COMPAT_ENGINES or 'BLENDER_EEVEE_NEXT' in panel.COMPAT_ENGINES


def get_standard_panels():
    """Find standard Blender panels that should be visible with our engine."""
    exclude_panels = {
        # Exclude render-specific panels we don't need (these clutter the UI)
        'RENDER_PT_simplify',
        'RENDER_PT_freestyle',
        'RENDER_PT_color_management_display_settings',
    }

    panels = []
    for attr_name in dir(bpy.types):
        panel = getattr(bpy.types, attr_name, None)
        if _is_compatible_standard_panel(panel, exclude_panels):
            panels.append(panel)

    return panels


# --- Keymap ---
addon_keymaps = []
_registered_panels = []

# Track previous engine to detect switch
_last_engine = [None]


def _configure_eevee_view3d_area(area) -> None:
    for space in area.spaces:
        if space.type == 'VIEW_3D':
            space.shading.type = 'MATERIAL'
            _set_existing_attrs(
                space.shading,
                (
                    ('render_pass', 'COMBINED'),
                    ('use_scene_lights', True),
                ),
            )
    area.tag_redraw()


def _init_eevee_viewport_shading() -> None:
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == 'VIEW_3D':
                _configure_eevee_view3d_area(area)
                return


def _on_engine_switch(scene):
    """Initialize viewport when user first switches to Nano Banana engine.
    Sets the viewport shading to match the current render_mode so the
    viewport is never blank on first selection."""
    try:
        props = getattr(scene, 'gemini_render', None)
        if not props:
            return

        if props.render_mode == 'EEVEE':
            # Regular Render — show Material Preview with Combined pass
            _init_eevee_viewport_shading()
        else:
            # Depth Map — show Material Preview with Mist pass
            from . import ui_panel
            ui_panel.on_render_mode_change(props, bpy.context)
    except Exception as e:
        print(f"[NANO BANANA] Engine switch viewport init error: {e}")


@bpy.app.handlers.persistent
def _depsgraph_update_handler(scene, depsgraph=None):
    """Detect when render engine changes to NANO_BANANA and initialise viewport."""
    try:
        current = scene.render.engine
        if current != _last_engine[0]:
            prev = _last_engine[0]
            _last_engine[0] = current
            if current == 'NANO_BANANA' and prev is not None:
                # User just switched to our engine — set up viewport
                _on_engine_switch(scene)
            elif current == 'NANODE_OMNI':
                props = getattr(scene, "gemini_render", None)
                aspect_ratio = getattr(props, "omni_aspect_ratio", "16:9") if props else "16:9"
                apply_omni_camera_aspect(scene, aspect_ratio)
    except Exception:
        pass


def register():
    bpy.utils.register_class(NanoBananaRenderEngine)
    bpy.utils.register_class(NanodeOmniRenderEngine)
    bpy.utils.register_class(BananaOTRender)

    # Add our engine to standard Blender panels
    for panel in get_standard_panels():
        if hasattr(panel, 'COMPAT_ENGINES'):
            panel.COMPAT_ENGINES.add('NANO_BANANA')
            panel.COMPAT_ENGINES.add('NANODE_OMNI')
            _registered_panels.append(panel)

    # Register F12 keymap override
    wm = bpy.context.window_manager
    kc = wm.keyconfigs.addon
    if kc:
        km = kc.keymaps.new(name='Screen', space_type='EMPTY')
        kmi = km.keymap_items.new("banana.ai_render", 'F12', 'PRESS')
        addon_keymaps.append((km, kmi))

    # Register engine-switch handler
    if _depsgraph_update_handler not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_depsgraph_update_handler)
    # Seed current engine so we don't trigger on addon load
    try:
        _last_engine[0] = bpy.context.scene.render.engine
    except Exception:
        _last_engine[0] = None


def unregister():
    reset_runtime_state()
    # Remove engine-switch handler
    if _depsgraph_update_handler in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_depsgraph_update_handler)

    # Remove keymaps
    for km, kmi in addon_keymaps:
        km.keymap_items.remove(kmi)
    addon_keymaps.clear()

    # Remove our engine from standard panels
    for panel in _registered_panels:
        if hasattr(panel, 'COMPAT_ENGINES'):
            panel.COMPAT_ENGINES.discard('NANO_BANANA')
            panel.COMPAT_ENGINES.discard('NANODE_OMNI')
    _registered_panels.clear()

    bpy.utils.unregister_class(BananaOTRender)
    bpy.utils.unregister_class(NanodeOmniRenderEngine)
    bpy.utils.unregister_class(NanoBananaRenderEngine)
