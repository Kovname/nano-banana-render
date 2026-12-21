"""
Background thread for AI image editing
Handles async editing without blocking UI
"""

import threading
import bpy
import os
import shutil
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from . import auth_utils

_RESOLUTION_MAX_DIM = {
    '8192': 8192,
    '8K': 8192,
    '4096': 4096,
    '4K': 4096,
    '2048': 2048,
    '2K': 2048,
    '1024': 1024,
    '1K': 1024,
}


@dataclass
class EditOptions:
    """Optional configuration parameters for an AI image edit request."""

    mask_path: Optional[str] = None
    reference_path: Optional[str] = None
    smart_points_json: str = ""
    size_params: tuple = ('AUTO', (1024, 1024))
    model_name: Optional[str] = None
    is_smart_points: bool = False
    background: Optional[str] = None
    image_task: Optional[str] = None


def _crop_to_aspect_ratio(result_img, width: int, height: int):
    """Center-crop PIL image to match target aspect ratio if needed."""
    res_w, res_h = result_img.size
    target_ratio = width / height
    result_ratio = res_w / res_h
    if abs(target_ratio - result_ratio) <= 0.01:
        return result_img
    if result_ratio > target_ratio:
        new_w = int(res_h * target_ratio)
        left = (res_w - new_w) // 2
        print(f"[NANO BANANA] Cropped width: {res_w} → {new_w} (removed {res_w - new_w}px sides)")
        return result_img.crop((left, 0, left + new_w, res_h))
    new_h = int(res_w / target_ratio)
    top = (res_h - new_h) // 2
    print(f"[NANO BANANA] Cropped height: {res_h} → {new_h} (removed {res_h - new_h}px top/bottom)")
    return result_img.crop((0, top, res_w, top + new_h))


def _ensure_png_mode(result_img):
    """Convert PIL image to RGB or RGBA for PNG output."""
    if result_img.mode in ('RGB', 'RGBA'):
        return result_img
    has_palette_alpha = (
        result_img.mode == 'P'
        and 'transparency' in getattr(result_img, 'info', {})
    )
    if result_img.mode in ('LA', 'PA') or has_palette_alpha:
        return result_img.convert('RGBA')
    return result_img.convert('RGB')


class ImageEditThread(threading.Thread):
    """Background thread for AI image editing"""

    def __init__(
        self,
        image_path: str,
        user_prompt: str,
        api_prompt: str,
        api_key: str,
        context,
        original_image_name: str,
        temp_dir: str,
        options: Optional[EditOptions] = None,
    ):
        super().__init__(daemon=True)
        opts = options or EditOptions()

        self.image_path = image_path
        self.user_prompt = user_prompt
        self.api_prompt = api_prompt
        self.mask_path = opts.mask_path
        self.reference_path = opts.reference_path
        self.api_key = api_key
        self.context = context
        self.original_image_name = original_image_name
        self.temp_dir = temp_dir
        self.smart_points_json = opts.smart_points_json
        self.resolution, self.original_size = opts.size_params
        self.model_name = opts.model_name
        self.is_smart_points = opts.is_smart_points
        self.background = opts.background
        self.image_task = opts.image_task

        self.result_image_data = None
        self.error_message = None

    def _read_fallback_dimensions(self) -> tuple:
        """Read image dimensions via PIL when Blender size was unavailable."""
        try:
            from PIL import Image
            with Image.open(self.image_path) as img:
                orig_w, orig_h = img.size
            print(f"[NANO BANANA] PIL fallback size: {orig_w}x{orig_h}")
            return orig_w, orig_h
        except Exception as e:
            print(f"[NANO BANANA] Could not read image size, defaulting to 1024x1024: {e}")
            return 1024, 1024

    def _resolve_target_dimensions(self) -> tuple:
        """Determine target width and height while preserving aspect ratio."""
        orig_w, orig_h = self.original_size
        print(f"[NANO BANANA] Original image size from Blender: {orig_w}x{orig_h}")

        if orig_w <= 0 or orig_h <= 0:
            orig_w, orig_h = self._read_fallback_dimensions()

        if self.resolution == 'AUTO':
            max_dim = max(max(orig_w, orig_h), 1024)
        else:
            max_dim = _RESOLUTION_MAX_DIM.get(self.resolution, 1024)

        largest_side = max(orig_w, orig_h)
        scale = (max_dim / largest_side) if largest_side > 0 else 1.0
        width = int(orig_w * scale)
        height = int(orig_h * scale)
        print(f"[NANO BANANA] Edit target resolution: {width}x{height} (Mode: {self.resolution}, max_dim: {max_dim})")
        return width, height

    def _run_direct_google_edit(self, width: int, height: int) -> tuple:
        """Execute image edit directly via Google Gemini API."""
        from .gemini_api import GeminiAPI
        print("[NANO BANANA] Calling Google API directly for EDIT...")
        gemini = GeminiAPI(api_key=self.api_key, model=self.model_name)
        image_data, _ = gemini.edit_image(
            image_path=self.image_path,
            edit_prompt=self.api_prompt,
            mask_path=self.mask_path,
            reference_image_path=self.reference_path,
            width=width,
            height=height,
            is_smart_points=self.is_smart_points,
            background=self.background,
            image_task=self.image_task,
        )
        return image_data, 0, -1

    def _run_server_edit(self, width: int, height: int) -> tuple:
        """Execute image edit via Nanode server API."""
        from . import beta_api
        from .gemini_api import GeminiAPI

        if self.is_smart_points:
            full_prompt = self.api_prompt
        else:
            prompt_builder = GeminiAPI.__new__(GeminiAPI)
            full_prompt = prompt_builder._build_edit_prompt(
                self.api_prompt,
                has_mask=bool(self.mask_path),
                has_reference=bool(self.reference_path),
                background=self.background,
                image_task=self.image_task,
            )

        gen_type = "upscale" if self.image_task == "UPSCALE" else "inpaint"
        print(f"[NANO BANANA] Calling beta_api.generate for {gen_type.upper()}...")
        print(f"  - Image: {self.image_path}")
        print(f"  - Prompt: {full_prompt[:200]}...")
        print(f"  - Mask: {self.mask_path}")
        print(f"  - Reference: {self.reference_path}")
        print(f"  - Smart Points: {self.is_smart_points}")
        print(f"  - Background: {self.background or 'default'}, Task: {self.image_task or 'default'}")

        return beta_api.generate(
            prompt=full_prompt,
            model=self.model_name,
            input_image_path=self.image_path,
            reference_image_path=self.reference_path,
            mask_image_path=self.mask_path,
            gen_type=gen_type,
            width=width,
            height=height,
            user_prompt=self.user_prompt,
            is_smart_points=self.is_smart_points,
            background=self.background,
            image_task=self.image_task,
        )

    def _post_process_result(self, image_data: bytes, width: int, height: int) -> bytes:
        """Crop and resize result to exact target dimensions without stretching."""
        try:
            from PIL import Image
            import io

            with Image.open(io.BytesIO(image_data)) as result_img:
                res_w, res_h = result_img.size
                if (res_w, res_h) == (width, height):
                    print(f"[NANO BANANA] AI result matches target dimensions perfectly: {width}x{height}")
                    return image_data

                print(f"[NANO BANANA] AI returned {res_w}x{res_h}, target is {width}x{height}")
                resample_filter = Image.Resampling.LANCZOS if hasattr(Image, 'Resampling') else Image.LANCZOS
                cropped = _crop_to_aspect_ratio(result_img, width, height)
                resized = cropped.resize((width, height), resample_filter)
                print(f"[NANO BANANA] Resized to exact target: {width}x{height}")

                out_bytes = io.BytesIO()
                _ensure_png_mode(resized).save(out_bytes, format='PNG')
                return out_bytes.getvalue()
        except Exception as e:
            print(f"[NANO BANANA] Warning: Could not post-process result: {e}")
            return image_data

    def _update_scene_props_main(self, new_balance: int, generation_id: int):
        """Update scene render balance and generation metadata in main thread."""
        if hasattr(bpy.context.scene, 'gemini_render'):
            props = bpy.context.scene.gemini_render
            props.beta_balance = new_balance
            props.last_generation_id = int(generation_id) if generation_id else 0
            props.last_generation_rated = False

    def _reset_editing_flag(self):
        """Reset editing status flag in main thread."""
        props = bpy.context.window_manager.nano_banana_editor
        props.is_editing = False

    def run(self):
        """Execute edit in background"""
        try:
            print("[NANO BANANA] Edit thread starting...")
            self._update_status("Sending to AI...")

            width, height = self._resolve_target_dimensions()

            if auth_utils.is_google_api_key(self.api_key):
                image_data, generation_id, new_balance = self._run_direct_google_edit(width, height)
            else:
                image_data, generation_id, new_balance = self._run_server_edit(width, height)

            print(f"[NANO BANANA] Edit completed: {len(image_data)} bytes")
            image_data = self._post_process_result(image_data, width, height)

            self.result_image_data = image_data
            from . import render_overlay
            render_overlay.hold_before_frame()
            render_overlay.prepare_after_frame_bytes(image_data)

            self._execute_in_main_thread(
                lambda: self._update_scene_props_main(new_balance, generation_id)
            )

            # Load result into Blender (history save deferred until reveal animation completes!)
            self._update_status("Loading result...")
            self._load_result_in_main_thread()

            self._update_status("Edit complete!")
            print("[NANO BANANA] Edit thread finished successfully")

        except Exception as e:
            from . import render_overlay
            render_overlay.stop_overlay()
            error_msg = str(e)
            print(f"[NANO BANANA] Edit thread error: {error_msg}")
            import traceback
            traceback.print_exc()
            self.error_message = error_msg
            self._update_status(f"Error: {error_msg[:50]}")

        finally:
            self._execute_in_main_thread(self._reset_editing_flag)

    def _update_status(self, message: str):
        """Update status in UI (main thread)"""
        def update():
            props = bpy.context.window_manager.nano_banana_editor
            props.status_text = message

        self._execute_in_main_thread(update)

    def _configure_loaded_image(self, new_image):
        """Configure colorspace, alpha mode, and pack newly loaded image."""
        if hasattr(new_image, 'colorspace_settings'):
            new_image.colorspace_settings.name = 'sRGB'
            print("[NANO BANANA] Set colorspace to sRGB")

        if new_image.channels == 4 and hasattr(new_image, 'alpha_mode'):
            new_image.alpha_mode = 'STRAIGHT'

        new_image.pack()

    def _swap_area_image_spaces(self, win, area, new_image) -> bool:
        """Swap any matching image spaces in an Image Editor area."""
        from . import render_engine
        swapped = False
        for space in area.spaces:
            if space.type != 'IMAGE_EDITOR':
                continue
            cur_img = getattr(space, 'image', None)
            if cur_img and cur_img.name == self.original_image_name:
                render_engine._swap_image_preserving_rect(win, area, space, new_image)
                swapped = True
        area.tag_redraw()
        return swapped

    def _swap_matching_image_editors(self, new_image) -> bool:
        """Seamlessly swap all open Image Editors displaying the original image."""
        wm = bpy.context.window_manager
        if not wm:
            return False
        swapped = False
        for win in wm.windows:
            for area in win.screen.areas:
                if area.type == 'IMAGE_EDITOR' and self._swap_area_image_spaces(win, area, new_image):
                    swapped = True
        return swapped

    def _display_result_image(self, new_image):
        """Display result image in existing Image Editors or open one."""
        from .threading_utils import ensure_image_editor_visible
        if self._swap_matching_image_editors(new_image):
            print("[NANO BANANA] Image Editor swapped seamlessly preserving frame rect")
            return
        if ensure_image_editor_visible(new_image):
            print("[NANO BANANA] All Image Editors updated")
        else:
            print("[NANO BANANA] Warning: No Image Editor found to display result")

    def _load_result_image(self):
        """Save, load, configure, and reveal result image on Blender's main thread."""
        try:
            import tempfile
            from . import render_overlay

            result_temp_dir = tempfile.mkdtemp(prefix="nano_banana_result_")
            result_path = os.path.join(result_temp_dir, "edited_result.png")

            with open(result_path, 'wb') as f:
                f.write(self.result_image_data)
            print(f"[NANO BANANA] Saved result to: {result_path}")

            timestamp = datetime.now().strftime("%H%M%S")
            new_image_name = f"{self.original_image_name}_edit_{timestamp}"

            if result_path in bpy.data.images:
                bpy.data.images.remove(bpy.data.images[result_path])

            new_image = bpy.data.images.load(result_path, check_existing=False)
            new_image.name = new_image_name
            self._configure_loaded_image(new_image)
            print(f"[NANO BANANA] Loaded result as: {new_image_name}")

            self._display_result_image(new_image)

            # Store for deferred history save right after reveal completes (zero stutter!)
            self.result_path_for_history = result_path
            self.result_image_name_for_history = new_image_name

            render_overlay.trigger_reveal_transition(
                target_image_names={new_image.name},
                match_render_result=False,
                on_complete=self._add_to_history,
            )

        except Exception as e:
            from . import render_overlay
            render_overlay.stop_overlay()
            print(f"[NANO BANANA] Error loading result: {e}")
            import traceback
            traceback.print_exc()

    def _load_result_in_main_thread(self):
        """Load edited image into Blender (main thread)"""
        if not self.result_image_data:
            return
        self._execute_in_main_thread(self._load_result_image)
    
    def _add_to_history(self):
        """Add edit to history (main thread)"""
        def add_history():
            try:
                props = bpy.context.window_manager.nano_banana_editor
                
                history_item = props.edit_history.add()
                history_item.prompt = self.user_prompt
                
                # Use the generated image for history (if available)
                if hasattr(self, 'result_image_name_for_history'):
                    history_item.image_name = self.result_image_name_for_history
                    history_item.filepath = getattr(self, 'result_path_for_history', "")
                else:
                    history_item.image_name = self.original_image_name
                    
                history_item.original_image_name = self.original_image_name
                    
                history_item.timestamp = datetime.now().strftime("%H:%M:%S")
                history_item.has_mask = bool(self.mask_path)
                
                # Store smart points JSON if present
                if hasattr(history_item, 'smart_points_json'):
                    history_item.smart_points_json = self.smart_points_json
                
                print(f"[NANO BANANA] Added edit to history: {self.user_prompt[:50]}")
                
            except Exception as e:
                print(f"[NANO BANANA] Error adding to history: {e}")
        
        self._execute_in_main_thread(add_history)
    
    def _cleanup_temp_files(self):
        """Clean up temporary files"""
        try:
            if os.path.exists(self.temp_dir):
                shutil.rmtree(self.temp_dir)
                print(f"[NANO BANANA] Cleaned up temp directory: {self.temp_dir}")
        except Exception as e:
            print(f"[NANO BANANA] Warning: Could not cleanup temp files: {e}")
    
    def _execute_in_main_thread(self, func):
        """Execute function in Blender's main thread"""
        try:
            # Use Blender's app.timers to execute in main thread
            bpy.app.timers.register(lambda: (func(), None)[1], first_interval=0.01)
        except Exception as e:
            print(f"[NANO BANANA] Error executing in main thread: {e}")

