"""
Image Editor panel for post-render editing with AI
Supports mask-based inpainting, style changes, and iterative refinement
"""

import bpy
import os
import time
from typing import Optional
from bpy.types import Panel, PropertyGroup, Operator
from bpy.props import StringProperty, BoolProperty, CollectionProperty, IntProperty, PointerProperty, EnumProperty
from .model_config import (
    IMAGE_BACKGROUND_ITEMS,
    IMAGE_MODEL_ITEMS,
    MODEL_MAP,
    get_image_cost,
    get_unsupported_resolution_message,
    normalize_background_mode,
    supports_direct_upscale,
    supports_image_resolution,
    supports_native_alpha,
)

# Smart Points — lazy import to keep module order clean
from . import smart_points as _sp

class EditHistoryItem(PropertyGroup):
    """Single edit in the session history"""
    
    prompt: StringProperty(
        name="Edit Prompt",
        description="Prompt used for this edit",
        default=""
    )
    
    image_name: StringProperty(
        name="Image Name",
        description="Name of image in bpy.data.images",
        default=""
    )
    
    timestamp: StringProperty(
        name="Timestamp",
        description="When this edit was made",
        default=""
    )
    
    has_mask: BoolProperty(
        name="Has Mask",
        description="Whether this edit used a mask",
        default=False
    )
    
    smart_points_json: StringProperty(
        name="Smart Points JSON",
        default=""
    )
    
    filepath: StringProperty(
        name="File Path",
        description="Path to the generated result image file",
        default=""
    )
    
    original_image_name: StringProperty(
        name="Original Image Name",
        description="Name of the original image in bpy.data.images before the edit",
        default=""
    )

class ImageEditorProperties(PropertyGroup):
    """Properties for Image Editor panel - stored in WindowManager for session persistence"""
    
    # Current edit prompt
    edit_prompt: StringProperty(
        name="Edit Prompt",
        description="Describe what you want to change in the image",
        default="",
        maxlen=500
    )
    
    # AI Model selection
    ai_model: EnumProperty(
        name="Model",
        description="Select which AI model to use for editing",
        items=IMAGE_MODEL_ITEMS,
        default='NANO_BANANA_3',
    )
    
    # Session history (kept in memory only - not saved in blend file)
    edit_history: CollectionProperty(
        type=EditHistoryItem,
        name="Edit History"
    )
    
    history_index: IntProperty(
        name="History Index",
        default=-1
    )
    
    # Current image being edited
    active_image: StringProperty(
        name="Active Image",
        description="Name of image currently being edited",
        default=""
    )
    
    # Original render context (to preserve settings)
    original_prompt: StringProperty(
        name="Original Prompt",
        description="Original prompt from initial render",
        default=""
    )
    
    # Style reference for editing
    use_reference_image: BoolProperty(
        name="Use Reference Image",
        description="Add objects or people from reference image to your scene",
        default=False
    )
    
    reference_image: PointerProperty(
        type=bpy.types.Image,
        name="Reference Image",
        description="Image containing object/person to add (works with inpainting to place at specific location)"
    )
    
    # Inpainting mode
    use_inpainting: BoolProperty(
        name="Use Inpainting",
        description="Draw what you want AI to create (inpainting)",
        default=False
    )

    # Smart Points mode
    use_smart_points: BoolProperty(
        name="Use Smart Points",
        description="Place numbered markers on the image and give each one a separate prompt",
        default=False
    )
    
    # Paint brush settings
    brush_size: bpy.props.IntProperty(
        name="Brush Size",
        description="Size of paint brush for masking",
        default=50,
        min=1,
        max=500,
        update=lambda self, context: update_brush_settings(self, context)
    )
    
    brush_color: bpy.props.FloatVectorProperty(
        name="Brush Color",
        description="Color for painting mask (white = edit area)",
        subtype='COLOR',
        default=(1.0, 1.0, 1.0),
        min=0.0,
        max=1.0,
        update=lambda self, context: update_brush_settings(self, context)
    )
    
    # UI state
    show_history: BoolProperty(
        name="Show History",
        description="Show edit history",
        default=False
    )
    
    # Status
    is_editing: BoolProperty(
        name="Is Editing",
        description="Whether AI edit is in progress",
        default=False
    )
    
    # Resolution selection for editing (aspect ratio preserved from input)
    resolution: bpy.props.EnumProperty(
        name="Resolution",
        description="Choose output resolution (aspect ratio preserved from input)",
        items=[
            ('AUTO', "Auto (Match Input)", "Keep original resolution and aspect ratio"),
            ('1024', "1K Base", "Scale to 1K base (preserves aspect ratio)"),
            ('2048', "2K Base", "Scale to 2K base (preserves aspect ratio)"),
            ('4096', "4K Base", "Scale to 4K base (preserves aspect ratio)"),
            ('8192', "8K Base", "Scale to 8K base — Nano Banana 3 only"),
        ],
        default='AUTO',
    )

    # Background / Native Alpha transparency (Nano Banana 3)
    background_mode: bpy.props.EnumProperty(
        name="Background",
        description="Output background mode — Transparent generates native RGBA PNG alpha (Nano Banana 3)",
        items=IMAGE_BACKGROUND_ITEMS,
        default='AUTO',
    )
    
    # Status
    status_text: StringProperty(
        name="Status",
        description="Current operation status",
        default="Ready to edit"
    )

    # Smart Points collection
    smart_points: CollectionProperty(
        type=_sp.SmartPointItem,
        name="Smart Points"
    )


OP_LOAD_HISTORY_EDIT = "nano_banana.load_history_edit"


def _has_valid_smart_points(props) -> bool:
    """Return True if smart points are enabled and all points have prompts."""
    if not (getattr(props, 'use_smart_points', False) and getattr(props, 'smart_points', None)):
        return False
    return len(props.smart_points) > 0 and all(pt.prompt.strip() for pt in props.smart_points)


def _save_image_blender_fallback(image, output_path: str):
    """Save a Blender image as PNG using Blender's native save()."""
    original_filepath = image.filepath_raw
    original_file_format = image.file_format
    try:
        image.filepath_raw = output_path
        image.file_format = 'PNG'
        image.save()
    finally:
        image.filepath_raw = original_filepath
        image.file_format = original_file_format


def _blender_image_to_srgb_uint8(image, is_reference: bool):
    """Convert Blender image float pixels to top-down sRGB uint8 numpy array."""
    import numpy as np

    w, h = image.size
    pixels = np.array(image.pixels[:]).reshape((h, w, image.channels))
    pixels = np.flip(pixels, axis=0)

    cs_name = image.colorspace_settings.name.lower()
    is_linear = any(tag in cs_name for tag in ('linear', 'scene', 'raw'))

    if is_linear:
        if not is_reference:
            print("[NANO BANANA] Image is linear, applying sRGB gamma...")
        rgb = np.clip(pixels[:, :, :3], 0.0, 1.0)
        pixels[:, :, :3] = np.where(
            rgb <= 0.0031308,
            rgb * 12.92,
            1.055 * np.power(rgb, 1.0 / 2.4) - 0.055,
        )
    else:
        if not is_reference:
            print("[NANO BANANA] Image is sRGB, direct export...")
        pixels = np.clip(pixels, 0.0, 1.0)

    return (pixels * 255.0 + 0.5).astype(np.uint8)


def _export_image_srgb_png(image, output_path: str, is_reference: bool = False):
    """Export a Blender image to sRGB PNG via PIL, falling back to image.save()."""
    if not is_reference:
        print("[NANO BANANA] Exporting image via PIL (sRGB-safe, no view transform)...")
        print(f"[NANO BANANA] Image colorspace: {image.colorspace_settings.name}")
        print(f"[NANO BANANA] Image size: {image.size[0]}x{image.size[1]}")

    try:
        from PIL import Image as PILImage

        pixels_u8 = _blender_image_to_srgb_uint8(image, is_reference)
        pil_img = (
            PILImage.fromarray(pixels_u8, 'RGBA')
            if image.channels == 4
            else PILImage.fromarray(pixels_u8[:, :, :3], 'RGB')
        )
        pil_img.save(output_path, 'PNG')
        label = "Reference exported via PIL" if is_reference else "PIL export successful"
        print(f"[NANO BANANA] {label}: {output_path}")
    except ImportError:
        if not is_reference:
            print("[NANO BANANA] PIL not available, falling back to image.save()...")
        _save_image_blender_fallback(image, output_path)
    except Exception as e:
        if not is_reference:
            print(f"[NANO BANANA] PIL export failed: {e}, falling back to image.save()...")
        _save_image_blender_fallback(image, output_path)


class NanoBananaPTImageEditor(Panel):
    """Main Image Editor panel for AI post-processing"""
    bl_label = "Nanode AI Editor"
    bl_idname = "NANO_BANANA_PT_image_editor"
    bl_space_type = 'IMAGE_EDITOR'
    bl_region_type = 'UI'
    bl_category = "Nanode AI Editor"

    @classmethod
    def poll(cls, context):
        """Only show if there's an image in the editor"""
        sima = context.space_data
        return sima and sima.image is not None

    def _draw_rating_section(self, box, scene_props):
        """Draw like/dislike buttons for the most recent generation."""
        if not (scene_props.last_generation_id > 0 and not scene_props.last_generation_rated):
            return
        rate_box = box.box()
        rate_box.label(text="Rate this result:", icon='QUESTION')
        row = rate_box.row(align=True)
        op_like = row.operator("banana.rate_generation", text="👍 Good")
        op_like.rating = "like"
        op_dislike = row.operator("banana.rate_generation", text="👎 Bad")
        op_dislike.rating = "dislike"

    def _draw_feedback_section(self, box, scene_props):
        """Draw feedback form or toggle button."""
        if scene_props.show_feedback:
            fb_box = box.box()
            label = (
                "Leave additional feedback (no bonus):"
                if scene_props.has_submitted_feedback
                else "Leave feedback (min. 50 chars) for +50 generations!"
            )
            fb_box.label(text=label, icon='INFO')
            fb_box.prop(scene_props, "feedback_text", text="")
            row = fb_box.row()
            row.enabled = len(scene_props.feedback_text.strip()) >= 50
            row.operator("banana.send_feedback", text="Submit Feedback", icon='CHECKMARK')
            return

        row = box.row()
        if scene_props.has_submitted_feedback:
            row.operator("banana.toggle_feedback", text="Thanks for your Feedback!", icon='CHECKMARK')
        else:
            row.operator("banana.toggle_feedback", text="Leave Feedback (+50 Credits)", icon='OUTLINER_OB_LIGHT')

    def _draw_account_section(self, layout, box, props, scene_props, has_token):
        """Draw login button or credits, cost, rating, and feedback UI."""
        if not has_token:
            row = layout.row()
            row.alert = True
            row.operator("banana.google_login", text="Login with Google", icon='URL')
            return

        res = getattr(props, 'resolution', '1024')
        cost = get_image_cost(props.ai_model, res)
        row = box.row()
        row.scale_y = 0.8
        if cost is None:
            row.alert = True
            row.label(text=get_unsupported_resolution_message(props.ai_model), icon='ERROR')
        else:
            row.label(text=f"Cost: {cost} credits per render")

        row = box.row(align=True)
        balance_text = f"Credits: {scene_props.beta_balance}" if scene_props.beta_balance >= 0 else "Credits: ..."
        row.label(text=balance_text)
        row.operator("banana.refresh_balance", text="", icon='FILE_REFRESH')
        op = row.operator("wm.url_open", text="Buy Credits", icon='PLUS')
        op.url = "https://nanode.tech/pricing/"

        self._draw_rating_section(box, scene_props)
        self._draw_feedback_section(box, scene_props)

    def _draw_output_settings_section(self, box, image, props):
        """Draw Render Result conversion, resolution, and background settings."""
        if image.type == 'RENDER_RESULT':
            box.separator()
            box.label(text="⚠️ Render Result is read-only", icon='INFO')
            row = box.row()
            row.scale_y = 1.2
            row.operator("nano_banana.convert_render_result", text="Convert to Editable", icon='IMAGE_RGB')

        box.label(text="Output Resolution:", icon='FULLSCREEN_ENTER')
        box.prop(props, "resolution", text="")

        if not supports_image_resolution(props.ai_model, props.resolution):
            row = box.row()
            row.alert = True
            row.label(text=get_unsupported_resolution_message(props.ai_model), icon='ERROR')

        bg_row = box.row()
        bg_row.enabled = supports_native_alpha(props.ai_model)
        bg_row.prop(props, "background_mode", text="Background")
        if not supports_native_alpha(props.ai_model):
            hint = box.row()
            hint.scale_y = 0.75
            hint.label(text="Select Nano Banana 3 for transparent RGBA", icon='INFO')

    def _draw_inpainting_section(self, layout, context, props):
        """Draw inpainting toggle, paint controls, and brush settings."""
        layout.separator()
        box = layout.box()
        row = box.row()
        row.prop(props, "use_inpainting", text="✏️ Inpainting", toggle=True)
        if not props.use_inpainting:
            return

        sima = context.space_data
        is_paint_mode = bool(sima and sima.mode == 'PAINT')

        row = box.row()
        row.scale_y = 1.5
        if is_paint_mode:
            row.operator("nano_banana.apply_inpaint", text="Apply Drawing", icon='NONE')
        else:
            row.operator("nano_banana.switch_to_paint", text="Draw", icon='NONE')

        settings_box = box.box()
        settings_box.label(text="Brush Settings:")
        settings_box.enabled = is_paint_mode
        col = settings_box.column(align=True)
        col.prop(props, "brush_size")
        col.prop(props, "brush_color", text="Color")

    def _draw_reference_image_section(self, layout, props):
        """Draw reference image toggle, picker, and usage hints."""
        layout.separator()
        box = layout.box()
        row = box.row()
        row.prop(props, "use_reference_image", text="📷 Reference Image", toggle=True)
        if not props.use_reference_image:
            return

        row = box.row(align=True)
        row.prop_search(props, "reference_image", bpy.data, "images", text="", icon='IMAGE_DATA')
        row.operator("nano_banana.load_reference_image", text="", icon='FILEBROWSER')

        if props.reference_image:
            row.operator("nano_banana.unlink_reference_image", text="", icon='X')
            box.label(text=f"✓ {props.reference_image.name}", icon='CHECKMARK')
            hint = "Draw WHERE (optional)" if props.use_inpainting else "Describe what/where to add"
            box.label(text=hint, icon='INFO')
        else:
            box.label(text="Click 📂 to load", icon='INFO')

    def _draw_primary_action_button(self, layout, props, has_sp):
        """Draw the main Apply AI Edit or inpainting Render button."""
        layout.separator()
        col = layout.column(align=True)
        col.scale_y = 1.8

        if props.is_editing:
            col.enabled = False
            icon = 'TIME' if props.use_inpainting else 'NONE'
            col.operator(OP_APPLY_EDIT, text="🔄 Processing...", icon=icon)
            return

        if props.use_inpainting:
            if props.edit_prompt.strip() or has_sp:
                col.operator(OP_APPLY_EDIT, text="Render", icon='NONE')
            else:
                col.enabled = False
                col.operator(OP_APPLY_EDIT, text="Enter prompt first", icon='INFO')
            return

        if props.edit_prompt.strip() or props.use_reference_image or has_sp:
            col.operator(OP_APPLY_EDIT, text="✨ Apply AI Edit", icon='NONE')
        else:
            col.enabled = False
            col.operator(OP_APPLY_EDIT, text="Enter prompt", icon='NONE')

    def _draw_nb3_tools_section(self, layout, props):
        """Draw Nano Banana 3 native Cutout (Alpha) and Direct Upscale buttons."""
        nb3_box = layout.box()
        nb3_box.label(text="Nano Banana 3 Tools:", icon='IMAGE_ALPHA')
        nb3_col = nb3_box.column(align=True)
        nb3_col.scale_y = 1.25
        nb3_ready = (
            not props.is_editing
            and supports_native_alpha(props.ai_model)
            and supports_direct_upscale(props.ai_model)
        )
        nb3_col.enabled = nb3_ready
        nb3_col.operator("nano_banana.remove_background", text="Remove Background (Alpha)", icon='IMAGE_ALPHA')

        upscale_res = props.resolution if props.resolution in {'2048', '4096', '8192'} else '2048'
        upscale_label = {'2048': '2K', '4096': '4K', '8192': '8K'}[upscale_res]
        nb3_col.operator("nano_banana.upscale_image", text=f"Direct Upscale ({upscale_label})", icon='FULLSCREEN_ENTER')
        if not supports_native_alpha(props.ai_model):
            hint_row = nb3_box.row()
            hint_row.scale_y = 0.75
            hint_row.label(text="Select Nano Banana 3 to enable", icon='INFO')

    def _draw_history_item(self, layout, context, item, actual_index, edit_number):
        """Draw a single entry in the edit history list."""
        from . import history_previews
        box = layout.box()

        header = box.row()
        header.label(text=f"Edit #{edit_number} \u2022 {item.timestamp}", icon='TIME')

        row = box.row()
        icon_id = history_previews.get_preview_icon_id_safe(item.filepath, item.image_name)
        if icon_id:
            row.template_icon(icon_value=icon_id, scale=4.0)
        else:
            col_icon = row.column()
            col_icon.scale_x = 0.5
            col_icon.scale_y = 4.0
            col_icon.label(text="", icon='IMAGE_DATA')

        col = row.column()
        prompt_prev = item.prompt[:40] + "..." if len(item.prompt) > 40 else item.prompt
        col.label(text=prompt_prev, icon='TEXT')

        actions = col.row(align=True)
        current_img = getattr(context.space_data, 'image', None) if context.space_data else None
        is_showing_result = bool(current_img and current_img.name == item.image_name)

        if is_showing_result and item.original_image_name:
            load_btn = actions.operator(OP_LOAD_HISTORY_EDIT, text="Show Original", icon='LOOP_BACK')
            load_btn.load_original = True
        else:
            load_btn = actions.operator(OP_LOAD_HISTORY_EDIT, text="Restore Edit", icon='IMAGE_DATA')
            load_btn.load_original = False
        load_btn.history_index = actual_index

        copy_btn = actions.operator("nano_banana.copy_prompt", text="Copy Prompt", icon='COPYDOWN')
        copy_btn.prompt_text = item.prompt

    def _draw_history_section(self, layout, context, props):
        """Draw toggleable edit history section."""
        total = len(props.edit_history)
        if total == 0:
            return
        layout.separator()
        row = layout.row()
        toggle_label = "Hide History" if props.show_history else f"History ({total} edits)"
        row.prop(props, "show_history", text=toggle_label, toggle=True, icon='TIME')
        if not props.show_history:
            return
        for i, item in enumerate(reversed(props.edit_history)):
            self._draw_history_item(layout, context, item, total - 1 - i, total - i)

    def draw(self, context):
        layout = self.layout
        image = context.space_data.image
        props = context.window_manager.nano_banana_editor

        # Image info & model selection
        box = layout.box()
        box.label(text=f"🖼️ {image.name}", icon='IMAGE_DATA')
        box.label(text=f"📏 {image.size[0]}x{image.size[1]}", icon='EMPTY_DATA')
        box.prop(props, "ai_model", text="Model")

        scene_props = context.scene.gemini_render
        prefs = context.preferences.addons.get(__package__)
        has_token = bool(prefs and hasattr(prefs.preferences, 'beta_token') and prefs.preferences.beta_token.strip())

        self._draw_account_section(layout, box, props, scene_props, has_token)
        self._draw_output_settings_section(box, image, props)

        # Edit prompt
        layout.separator()
        box = layout.box()
        box.label(text="Edit Instructions:", icon='TEXT')
        box.prop(props, "edit_prompt", text="")

        self._draw_inpainting_section(layout, context, props)

        # Smart Points mode
        layout.separator()
        box = layout.box()
        box.row().prop(props, "use_smart_points", text="📍 Smart Points", toggle=True)
        if props.use_smart_points:
            _sp.draw_smart_points_ui(box, props)

        self._draw_reference_image_section(layout, props)
        self._draw_primary_action_button(layout, props, _has_valid_smart_points(props))

        # Quick actions
        layout.separator()
        box = layout.box()
        box.label(text="Finalize & Adjust:", icon='IMAGE_RGB')
        col = box.column(align=True)
        col.scale_y = 1.3
        col.enabled = not props.is_editing
        col.operator("nano_banana.finalize_composite", text="Finalize Composite")

        self._draw_nb3_tools_section(layout, props)

        layout.separator()
        row = layout.row(align=True)
        row.scale_y = 1.2
        row.operator("nano_banana.rerender_image", text="Re-render", icon='FILE_REFRESH')

        # Status
        layout.separator()
        box = layout.box()
        box.label(text=props.status_text, icon='INFO')

        self._draw_history_section(layout, context, props)




class NanoBananaCopyPrompt(Operator):
    """Copy a prompt text to clipboard"""
    bl_idname = "nano_banana.copy_prompt"
    bl_label = "Copy Prompt"
    bl_options = {'REGISTER', 'INTERNAL'}
    
    prompt_text: StringProperty(default="")
    
    def execute(self, context):
        context.window_manager.clipboard = self.prompt_text
        self.report({'INFO'}, "Prompt copied to clipboard")
        return {'FINISHED'}


OP_APPLY_EDIT = "nano_banana.apply_edit"
MSG_NO_IMAGE = "No image in editor"


class NanoBananaOTApplyEdit(Operator):
    """Apply AI edit to the current image"""
    bl_idname = OP_APPLY_EDIT
    bl_label = "Apply AI Edit"
    bl_options = {'REGISTER'}

    override_prompt: StringProperty(default="", options={'HIDDEN', 'SKIP_SAVE'})
    image_task: StringProperty(default="", options={'HIDDEN', 'SKIP_SAVE'})
    force_background: StringProperty(default="", options={'HIDDEN', 'SKIP_SAVE'})
    force_resolution: StringProperty(default="", options={'HIDDEN', 'SKIP_SAVE'})
    
    def _validate_edit_request(self, context, props, cfg) -> Optional[tuple]:
        """Validate prompt, auth token, model capabilities; return (token, background_param) or None."""
        is_special = cfg["is_special"]
        if not is_special and not props.edit_prompt.strip() and not props.use_reference_image and not cfg["has_sp"]:
            self.report({'ERROR'}, "Enter edit instructions or select reference image")
            return None

        prefs = context.preferences.addons.get(__package__)
        token = prefs.preferences.beta_token.strip() if (prefs and hasattr(prefs.preferences, 'beta_token')) else ""
        if not token:
            self.report({'ERROR'}, "Beta token not set. Enter it in addon preferences.")
            return None

        if not supports_image_resolution(props.ai_model, cfg["resolution"]):
            self.report({'ERROR'}, get_unsupported_resolution_message(props.ai_model))
            return None

        if self.force_background and self.force_background.upper() == 'TRANSPARENT' and not supports_native_alpha(props.ai_model):
            self.report({'ERROR'}, "Transparent background (RGBA) requires Nano Banana 3")
            return None

        if cfg["task"] == "UPSCALE" and not supports_direct_upscale(props.ai_model):
            self.report({'ERROR'}, "Direct Upscale requires Nano Banana 3")
            return None

        requested_bg = self.force_background or getattr(props, 'background_mode', 'AUTO')
        background_param = normalize_background_mode(requested_bg) if supports_native_alpha(props.ai_model) else None
        return token, background_param

    def _prepare_smart_points_prompt(self, image, props, api_prompt: str) -> Optional[tuple]:
        """Build Smart Points composite and prompt; return (sp_json_str, composite_path, api_prompt) or None."""
        import json
        sp_data = [
            {"x": p.pos_x, "y": p.pos_y, "prompt": p.prompt, "color": list(p.color)}
            for p in props.smart_points
        ]
        sp_json_str = json.dumps(sp_data)
        composite_path, _ = _sp.build_composite(image, props.smart_points)
        if not composite_path:
            props.is_editing = False
            self.report({'ERROR'}, "Failed to build Smart Points composite")
            return None

        sp_prompt = _sp.build_prompt(props.smart_points)
        combined = f"{sp_prompt}\n\nADDITIONAL INSTRUCTIONS:\n{api_prompt}" if api_prompt.strip() else sp_prompt
        print("[SMART POINTS] Composite ready as reference, prompt built")
        return sp_json_str, composite_path, combined

    def _prepare_edit_inputs(self, image, props, temp_dir: str, cfg: dict) -> Optional[dict]:
        """Export input/reference images, inpaint guide, and Smart Points composite."""
        image_path = os.path.join(temp_dir, "original.png")
        _export_image_srgb_png(image, image_path, is_reference=False)

        reference_path = None
        if not cfg["is_special"] and props.use_reference_image and props.reference_image:
            reference_path = os.path.join(temp_dir, "reference.png")
            _export_image_srgb_png(props.reference_image, reference_path, is_reference=True)

        inpaint_guide_path = None
        if not cfg["is_special"] and props.use_inpainting:
            inpaint_guide_path = self._extract_inpaint_guide(image, temp_dir)
            if not inpaint_guide_path:
                props.is_editing = False
                self.report({'WARNING'}, "No drawing found. Click Draw and paint something!")
                return None
            print(f"[NANO BANANA] Extracted inpaint guide: {inpaint_guide_path}")

        base_prompt = self.override_prompt.strip() or props.edit_prompt
        user_prompt, api_prompt = base_prompt, base_prompt
        sp_json_str = ""

        if cfg["has_sp"]:
            sp_result = self._prepare_smart_points_prompt(image, props, api_prompt)
            if sp_result is None:
                return None
            sp_json_str, reference_path, api_prompt = sp_result

        return {
            "image_path": image_path,
            "reference_path": reference_path,
            "mask_path": inpaint_guide_path,
            "user_prompt": user_prompt,
            "api_prompt": api_prompt,
            "sp_json_str": sp_json_str,
        }

    def execute(self, context):
        props = context.window_manager.nano_banana_editor
        image = context.space_data.image

        if not image:
            self.report({'ERROR'}, MSG_NO_IMAGE)
            return {'CANCELLED'}

        effective_task = (self.image_task or "").strip().upper() or None
        is_special = bool(self.override_prompt.strip()) or bool(effective_task)
        cfg = {
            "resolution": self.force_resolution or props.resolution,
            "task": effective_task,
            "is_special": is_special,
            "has_sp": (not is_special) and _has_valid_smart_points(props),
        }

        validated = self._validate_edit_request(context, props, cfg)
        if validated is None:
            return {'CANCELLED'}
        token, background_param = validated

        props.is_editing = True
        props.status_text = "Starting AI edit..."

        try:
            import tempfile
            from . import image_edit_thread, render_overlay

            temp_dir = tempfile.mkdtemp(prefix="nano_banana_edit_")
            inputs = self._prepare_edit_inputs(image, props, temp_dir, cfg)
            if inputs is None:
                return {'CANCELLED'}

            model_name = MODEL_MAP.get(props.ai_model, 'gemini-nano-banana-3')
            options = image_edit_thread.EditOptions(
                mask_path=inputs["mask_path"],
                reference_path=inputs["reference_path"],
                smart_points_json=inputs["sp_json_str"],
                size_params=(cfg["resolution"], (image.size[0], image.size[1])),
                model_name=model_name,
                is_smart_points=cfg["has_sp"],
                background=background_param,
                image_task=cfg["task"],
            )
            thread = image_edit_thread.ImageEditThread(
                image_path=inputs["image_path"],
                user_prompt=inputs["user_prompt"],
                api_prompt=inputs["api_prompt"],
                api_key=token,
                context=context,
                original_image_name=image.name,
                temp_dir=temp_dir,
                options=options,
            )

            render_overlay.start_overlay_main_thread(
                inputs["image_path"],
                is_depth=False,
                target_image_names={image.name},
                match_render_result=False,
            )

            thread.start()
            print(f"[NANO BANANA] Edit thread started with model: {model_name}")

            if cfg["has_sp"]:
                props.smart_points.clear()
                _sp.remove_draw_handler()

            self.report({'INFO'}, "AI edit started in background...")

        except Exception as e:
            from . import render_overlay
            render_overlay.stop_overlay()
            props.is_editing = False
            props.status_text = f"Error: {str(e)}"
            self.report({'ERROR'}, f"Failed to start edit: {str(e)}")
            return {'CANCELLED'}

        return {'FINISHED'}
    
    def _extract_inpaint_guide(self, image: bpy.types.Image, temp_dir: str) -> Optional[str]:
        """Extract user's drawing (inpainting guide) for AI to understand what to create"""
        try:
            print(f"[NANO BANANA] Extracting inpaint guide from: {image.name}")
            
            width, height = image.size
            
            # Force update pixels
            image.update()
            
            # Try PIL method first (better)
            try:
                from PIL import Image as PILImage
                import numpy as np
                
                print("[NANO BANANA] Using PIL for inpaint extraction")
                
                pixels = list(image.pixels[:])
                
                if image.channels >= 3:
                    pixel_array = np.array(pixels).reshape((height, width, image.channels))
                    rgb = pixel_array[:, :, :3]
                    
                    # Detect painted areas (any non-black color)
                    has_paint = np.any(rgb > 0.05, axis=2)
                    painted_pixels = int(np.sum(has_paint))
                    
                    print(f"[NANO BANANA] Painted pixels: {painted_pixels}")
                    
                    if painted_pixels < 50:
                        print("[NANO BANANA] Not enough drawing - draw more!")
                        return None
                    
                    # Save colored guide
                    guide_path = os.path.join(temp_dir, "inpaint_guide.png")
                    rgb_uint8 = (rgb * 255).astype(np.uint8)
                    rgb_uint8 = np.flipud(rgb_uint8)
                    
                    pil_guide = PILImage.fromarray(rgb_uint8, mode='RGB')
                    pil_guide.save(guide_path)
                    
                    print(f"[NANO BANANA] Inpaint guide saved: {guide_path}")
                    return guide_path
                else:
                    print("[NANO BANANA] Image needs RGB channels")
                    return None
                    
            except ImportError as e:
                print(f"[NANO BANANA] PIL not available: {e}")
                print("[NANO BANANA] Using Blender native save method...")
                
                # Fallback: use Blender's native save
                guide_path = os.path.join(temp_dir, "inpaint_guide.png")
                
                # Save image directly using Blender
                original_path = image.filepath_raw
                original_format = image.file_format
                
                try:
                    image.filepath_raw = guide_path
                    image.file_format = 'PNG'
                    image.save()
                    
                    print(f"[NANO BANANA] Inpaint guide saved (Blender method): {guide_path}")
                    
                    # Check if file exists
                    if os.path.exists(guide_path):
                        file_size = os.path.getsize(guide_path)
                        print(f"[NANO BANANA] File saved successfully: {file_size} bytes")
                        return guide_path
                    else:
                        print("[NANO BANANA] File not created!")
                        return None
                        
                finally:
                    # Restore original settings
                    image.filepath_raw = original_path
                    image.file_format = original_format
                
        except Exception as e:
            print(f"[NANO BANANA] Error: {e}")
            import traceback
            traceback.print_exc()
            return None


class NanoBananaOTFinalizeComposite(Operator):
    """Finalize composite - unify colors, contrast, lighting across entire image"""
    bl_idname = "nano_banana.finalize_composite"
    bl_label = "Finalize Composite"
    bl_description = "Unify colors, contrast, and lighting to create seamless photorealistic result"
    bl_options = {'REGISTER'}
    
    def execute(self, context):
        if not context.space_data or context.space_data.type != 'IMAGE_EDITOR':
            self.report({'ERROR'}, "Must be in Image Editor")
            return {'CANCELLED'}
        
        current_image = context.space_data.image
        if not current_image:
            self.report({'ERROR'}, "No image to finalize")
            return {'CANCELLED'}
        
        # Call apply edit with special mode without overwriting user prompt
        bpy.ops.nano_banana.apply_edit(override_prompt="[FINALIZE_COMPOSITE]")
        
        self.report({'INFO'}, "Finalizing composite - unifying colors, contrast, lighting...")
        return {'FINISHED'}


class NanoBananaOTRemoveBackground(Operator):
    """Segment foreground subject onto a native transparent RGBA background (Nano Banana 3)"""
    bl_idname = "nano_banana.remove_background"
    bl_label = "Remove Background (Alpha)"
    bl_description = "Isolate the foreground subject onto a transparent RGBA PNG background using Nano Banana 3"
    bl_options = {'REGISTER'}

    def execute(self, context):
        props = context.window_manager.nano_banana_editor
        if not context.space_data or context.space_data.type != 'IMAGE_EDITOR' or not context.space_data.image:
            self.report({'ERROR'}, MSG_NO_IMAGE)
            return {'CANCELLED'}
        if not supports_native_alpha(props.ai_model):
            self.report({'ERROR'}, "Remove Background requires Nano Banana 3")
            return {'CANCELLED'}

        bpy.ops.nano_banana.apply_edit(
            override_prompt="[REMOVE_BACKGROUND]",
            force_background="transparent",
        )
        self.report({'INFO'}, "Extracting subject onto transparent RGBA background...")
        return {'FINISHED'}


class NanoBananaOTUpscaleImage(Operator):
    """Direct AI upsampling to 2K, 4K, or 8K with Nano Banana 3"""
    bl_idname = "nano_banana.upscale_image"
    bl_label = "Direct Upscale"
    bl_description = "Upscale image to 2K, 4K, or 8K while preserving composition and aspect ratio (Nano Banana 3)"
    bl_options = {'REGISTER'}

    def execute(self, context):
        props = context.window_manager.nano_banana_editor
        if not context.space_data or context.space_data.type != 'IMAGE_EDITOR' or not context.space_data.image:
            self.report({'ERROR'}, MSG_NO_IMAGE)
            return {'CANCELLED'}
        if not supports_direct_upscale(props.ai_model):
            self.report({'ERROR'}, "Direct Upscale requires Nano Banana 3")
            return {'CANCELLED'}

        target_res = props.resolution if props.resolution in {'2048', '4096', '8192'} else '2048'
        label = {'2048': '2K', '4096': '4K', '8192': '8K'}[target_res]
        bpy.ops.nano_banana.apply_edit(
            override_prompt="[UPSCALE]",
            image_task="UPSCALE",
            force_resolution=target_res,
        )
        self.report({'INFO'}, f"Upscaling image directly to {label} with Nano Banana 3...")
        return {'FINISHED'}


class NanoBananaOTRerenderImage(Operator):
    """Re-render the image with the same settings (variation)"""
    bl_idname = "nano_banana.rerender_image"
    bl_label = "Re-render Image"
    bl_description = "Generate a new variation with the same prompt and settings"
    bl_options = {'REGISTER'}
    
    def execute(self, context):
        props = context.window_manager.nano_banana_editor
        sima = context.space_data
        image = sima.image
        
        if not image:
            self.report({'ERROR'}, MSG_NO_IMAGE)
            return {'CANCELLED'}
        
        # Check if we have history to pull from
        if len(props.edit_history) == 0:
            self.report({'INFO'}, "No edit history - use 'Apply AI Edit' first")
            return {'CANCELLED'}
        
        # Get last edit from history
        last_edit = props.edit_history[-1]
        
        if last_edit.prompt == "[REMOVE_BACKGROUND]":
            bpy.ops.nano_banana.remove_background()
        elif last_edit.prompt == "[UPSCALE]":
            bpy.ops.nano_banana.upscale_image()
        elif last_edit.prompt == "[FINALIZE_COMPOSITE]":
            bpy.ops.nano_banana.finalize_composite()
        else:
            props.edit_prompt = last_edit.prompt
            bpy.ops.nano_banana.apply_edit()
        
        self.report({'INFO'}, "Re-rendering with previous settings...")
        return {'FINISHED'}


class NanoBananaOTSaveVersion(Operator):
    """Save current image as a new version"""
    bl_idname = "nano_banana.save_version"
    bl_label = "Save Version"
    bl_options = {'REGISTER'}
    
    def execute(self, context):
        sima = context.space_data
        image = sima.image
        
        if not image:
            self.report({'ERROR'}, MSG_NO_IMAGE)
            return {'CANCELLED'}
        
        try:
            # Create a copy of the image
            new_image = image.copy()
            new_image.name = f"{image.name}_v{len(context.window_manager.nano_banana_editor.edit_history) + 1}"
            
            self.report({'INFO'}, f"Saved as {new_image.name}")
            return {'FINISHED'}
            
        except Exception as e:
            self.report({'ERROR'}, f"Failed to save version: {str(e)}")
            return {'CANCELLED'}


class NanoBananaOTLoadHistoryEdit(Operator):
    """Load edit from history"""
    bl_idname = "nano_banana.load_history_edit"
    bl_label = "Load History Edit"
    bl_options = {'REGISTER'}
    
    history_index: IntProperty()
    load_original: bpy.props.BoolProperty(default=False)
    
    def _restore_smart_points(self, props, item):
        """Restore Smart Points from a history item or disable Smart Points mode."""
        props.smart_points.clear()
        if not (hasattr(item, 'smart_points_json') and item.smart_points_json):
            props.use_smart_points = False
            _sp.remove_draw_handler()
            return

        try:
            import json
            sp_data = json.loads(item.smart_points_json)
            if not sp_data:
                return
            props.use_smart_points = True
            for pt_data in sp_data:
                pt = props.smart_points.add()
                pt.pos_x = pt_data.get("x", 0.5)
                pt.pos_y = pt_data.get("y", 0.5)
                pt.prompt = pt_data.get("prompt", "")
                col = pt_data.get("color", [1, 0, 0, 1])
                if len(col) == 4:
                    pt.color = col
                pt.number = len(props.smart_points)
            if len(props.smart_points) > 0:
                _sp.ensure_draw_handler()
        except Exception as e:
            print(f"[NANO BANANA] Failed to load smart points from history: {e}")

    def execute(self, context):
        props = context.window_manager.nano_banana_editor

        if self.history_index < 0 or self.history_index >= len(props.edit_history):
            self.report({'ERROR'}, "Invalid history index")
            return {'CANCELLED'}

        item = props.edit_history[self.history_index]
        props.edit_prompt = item.prompt

        target_image_name = item.original_image_name if self.load_original else item.image_name
        if target_image_name and target_image_name in bpy.data.images:
            context.space_data.image = bpy.data.images[target_image_name]
            label = 'Original' if self.load_original else 'Result'
            self.report({'INFO'}, f"Loaded {label} from {item.timestamp}")
        else:
            self.report({'WARNING'}, f"Image {target_image_name} not found in memory")

        self._restore_smart_points(props, item)
        return {'FINISHED'}


def _restore_render_image_settings(settings, old_media_type, saved_attrs):
    """Restore saved scene render.image_settings fields."""
    if old_media_type is not None and hasattr(settings, 'media_type'):
        try:
            settings.media_type = old_media_type
        except TypeError:
            pass
    for attr, val in saved_attrs:
        try:
            setattr(settings, attr, val)
        except TypeError:
            pass


def _save_render_as_png(image, scene, temp_path: str):
    """Bake view transform to an 8-bit RGBA PNG while preserving scene settings."""
    settings = scene.render.image_settings
    old_media_type = getattr(settings, 'media_type', None)
    saved_attrs = (
        ('file_format', settings.file_format),
        ('color_mode', settings.color_mode),
        ('color_depth', settings.color_depth),
    )
    if hasattr(settings, 'media_type'):
        settings.media_type = 'IMAGE'
    settings.file_format = 'PNG'
    settings.color_mode = 'RGBA'
    settings.color_depth = '8'
    try:
        image.save_render(temp_path, scene=scene)
    finally:
        _restore_render_image_settings(settings, old_media_type, saved_attrs)


def _cleanup_temp_if_packed(new_image, temp_path: str):
    """Remove temporary PNG file only when Blender successfully packed the image."""
    if new_image.packed_file:
        try:
            os.remove(temp_path)
        except OSError:
            pass
    else:
        print(f"[NANO BANANA] Warning: Image not packed, keeping temp file: {temp_path}")


class NanoBananaOTConvertRenderResult(Operator):
    """Convert Render Result to editable image with correct colors"""
    bl_idname = "nano_banana.convert_render_result"
    bl_label = "Convert Render Result"
    bl_options = {'REGISTER'}

    def execute(self, context):
        sima = context.space_data
        if not sima or not sima.image:
            return {'CANCELLED'}

        image = sima.image
        if image.type != 'RENDER_RESULT':
            self.report({'INFO'}, "Image is already editable")
            return {'FINISHED'}

        try:
            import tempfile
            temp_path = os.path.join(tempfile.gettempdir(), f"render_convert_{int(time.time())}.png")
            _save_render_as_png(image, context.scene, temp_path)

            new_image = bpy.data.images.load(temp_path)
            new_image.name = f"Editable_Render_{len(bpy.data.images)}"
            new_image.pack()
            _cleanup_temp_if_packed(new_image, temp_path)

            sima.image = new_image
            self.report({'INFO'}, f"Converted to {new_image.name}")
            return {'FINISHED'}

        except Exception as e:
            self.report({'ERROR'}, f"Conversion failed: {str(e)}")
            return {'CANCELLED'}


def _disable_unified_paint(ts, paint):
    """Disable unified brush size/color on Blender 4.x and 5.0+."""
    ups = getattr(paint, 'unified_paint_settings', None) or getattr(ts, 'unified_paint_settings', None)
    if not ups:
        return
    try:
        ups.use_unified_size = False
        ups.use_unified_color = False
    except Exception:
        pass


def _ensure_draw_brush(paint):
    """Activate or assign the Draw brush across Blender 4.x and 5.0+."""
    if paint.brush:
        return
    try:
        bpy.ops.brush.asset_activate(
            asset_library_type='ESSENTIALS',
            relative_asset_identifier="brushes\\essentials_brushes-texture_paint.blend\\Brush\\Draw",
        )
        print("[NANO BANANA] Activated Draw brush via asset_activate")
    except Exception as e1:
        print(f"[NANO BANANA] asset_activate failed: {e1}")
        try:
            if 'Draw' in bpy.data.brushes:
                paint.brush = bpy.data.brushes['Draw']
                print("[NANO BANANA] Set Draw brush via direct assignment")
        except Exception as e2:
            print(f"[NANO BANANA] Direct brush assignment also failed: {e2}")


def _configure_paint_brush(context, props):
    """Configure Image Paint brush size, color, and strength."""
    ts = context.tool_settings
    paint = ts.image_paint
    if not paint:
        return
    _disable_unified_paint(ts, paint)
    _ensure_draw_brush(paint)

    brush = paint.brush
    if not brush:
        print("[NANO BANANA] Warning: No brush available after setup")
        return
    try:
        brush.size = props.brush_size
        brush.color = (props.brush_color[0], props.brush_color[1], props.brush_color[2])
        brush.strength = 1.0
        print(f"[NANO BANANA] Brush configured: size={brush.size}, color={brush.color[:]}")
    except Exception as e:
        print(f"[NANO BANANA] Could not set brush properties: {e}")


class NanoBananaOTSwitchToPaint(Operator):
    """Switch Image Editor to Paint mode"""
    bl_idname = "nano_banana.switch_to_paint"
    bl_label = "Start Paint"
    bl_options = {'REGISTER'}

    def execute(self, context):
        props = context.window_manager.nano_banana_editor
        sima = context.space_data

        if not sima or not sima.image:
            self.report({'ERROR'}, MSG_NO_IMAGE)
            return {'CANCELLED'}

        image = sima.image
        if image.type == 'RENDER_RESULT':
            self.report({'INFO'}, "Converting Render Result to editable image...")
            bpy.ops.nano_banana.convert_render_result()
            if sima.image == image:
                return {'CANCELLED'}

        try:
            sima.mode = 'PAINT'
            _configure_paint_brush(context, props)
            self.report({'INFO'}, "Draw mode")
            return {'FINISHED'}
        except Exception as e:
            self.report({'ERROR'}, f"Failed: {str(e)}")
            return {'CANCELLED'}


class NanoBananaOTApplyInpaint(Operator):
    """Apply inpainting - save drawing as new image"""
    bl_idname = "nano_banana.apply_inpaint"
    bl_label = "Apply Drawing"
    bl_options = {'REGISTER'}
    
    def execute(self, context):
        sima = context.space_data
        
        if not sima or not sima.image:
            return {'CANCELLED'}
        
        try:
            current_image = sima.image
            props = context.window_manager.nano_banana_editor
            
            # Update pixels to ensure latest changes
            current_image.update()
            
            # Save current image to history BEFORE creating copy
            from datetime import datetime
            
            # Create a backup copy for history
            history_image = current_image.copy()
            history_image.name = f"{current_image.name}_history_{len(props.edit_history)}"
            
            # If the image is already packed, we don't need to pack it again, 
            # but copy() might lose the packed data reference if not careful.
            # However, for a fresh copy, we should try to pack it to ensure it stays.
            try:
                if not history_image.packed_file:
                     history_image.pack() 
            except Exception as e:
                print("[NANO BANANA] Warning: Could not pack history image: %s" % e)
            
            history_item = props.edit_history.add()
            history_item.prompt = "[Inpaint sketch applied]"
            history_item.image_name = history_image.name # Point to the BACKUP copy
            history_item.timestamp = datetime.now().strftime("%H:%M:%S")
            history_item.has_mask = True
            
            print("[NANO BANANA] Saved history backup: %s" % history_image.name)
            
            # Create duplicate with drawing
            new_image = current_image.copy()
            new_image.name = f"{current_image.name}_inpaint"
            
            # Copy pixel data
            new_image.pixels = list(current_image.pixels[:])
            new_image.update()
            
            # Try to pack (skip if fails - not critical)
            try:
                new_image.pack()
                print("[NANO BANANA] Packed into blend file")
            except Exception as pack_error:
                print(f"[NANO BANANA] Pack failed (not critical): {pack_error}")
            
            # Switch to duplicate
            sima.image = new_image
            
            # Switch to view mode
            sima.mode = 'VIEW'
            
            print(f"[NANO BANANA] Created inpaint copy: {new_image.name}")
            self.report({'INFO'}, f"Original saved to history! Drawing saved as {new_image.name}")
            
            return {'FINISHED'}
            
        except Exception as e:
            import traceback
            print(f"[NANO BANANA] Error creating inpaint copy: {e}")
            traceback.print_exc()
            self.report({'ERROR'}, f"Failed: {str(e)}")
            return {'CANCELLED'}


def _get_image_editor_area_space(context):
    """Find and return the active Image Editor area and space."""
    for area in context.screen.areas:
        if area.type == 'IMAGE_EDITOR':
            for space in area.spaces:
                if space.type == 'IMAGE_EDITOR' and space.image:
                    return area, space
    return None, None

def _setup_brush_compatibility(context, paint, brush_size, brush_color):
    """Setup brush properties with compatibility for Blender 4.x and 5.0."""
    try:
        ts = context.tool_settings
        # Disable unified paint settings
        ups = getattr(paint, 'unified_paint_settings', None)
        if ups is None:
            ups = getattr(ts, 'unified_paint_settings', None)
        
        if ups:
            try:
                ups.use_unified_size = False
                ups.use_unified_color = False
            except Exception:
                pass
        
        brush = paint.brush
        if not brush:
            # Blender 5.0: use asset_activate
            try:
                bpy.ops.brush.asset_activate(
                    asset_library_type='ESSENTIALS',
                    relative_asset_identifier="brushes\\essentials_brushes-texture_paint.blend\\Brush\\Draw"
                )
                brush = paint.brush
            except Exception:
                # Blender 4.x fallback
                if 'Draw' in bpy.data.brushes:
                    paint.brush = bpy.data.brushes['Draw']
                    brush = paint.brush
        
        if brush:
            brush.size = brush_size
            brush.color = (brush_color[0], brush_color[1], brush_color[2])
            brush.strength = 1.0
            brush.blend = 'MIX'
            return True
    except Exception as e:
        print(f"[NANO BANANA] Brush setup error: {e}")
    return False

def on_mask_toggle(self, context):
    """Handle mask toggle - switch to Paint mode automatically
    Compatible with Blender 4.x and 5.0+
    """
    try:
        area, space = _get_image_editor_area_space(context)
        if not area or not space:
            return
            
        if self.use_mask:
            # Switch to Paint mode
            with context.temp_override(area=area, space_data=space):
                space.mode = 'PAINT'
                print("[NANO BANANA] Switched to Paint mode")
                
                ts = context.tool_settings
                if hasattr(ts, 'image_paint'):
                    _setup_brush_compatibility(context, ts.image_paint, self.brush_size, self.brush_color)
        else:
            # Switch to View mode
            with context.temp_override(area=area, space_data=space):
                space.mode = 'VIEW'
                print("[NANO BANANA] Switched to View mode")
        
        area.tag_redraw()
                        
    except Exception as e:
        import traceback
        print(f"[NANO BANANA] Mask toggle error: {e}")
        traceback.print_exc()


class NanoBananaOTLoadReferenceImage(Operator):
    """Load reference image from file without switching Image Editor"""
    bl_idname = "nano_banana.load_reference_image"
    bl_label = "Load Reference Image"
    bl_options = {'REGISTER'}
    
    filepath: bpy.props.StringProperty(subtype="FILE_PATH")
    filter_image: bpy.props.BoolProperty(default=True, options={'HIDDEN'})
    
    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}
    
    def execute(self, context):
        try:
            props = context.window_manager.nano_banana_editor
            
            # Load image without switching Image Editor
            if self.filepath:
                # Check if already loaded
                image_name = os.path.basename(self.filepath)
                if image_name in bpy.data.images:
                    loaded_image = bpy.data.images[image_name]
                    print(f"[NANO BANANA] Using existing image: {image_name}")
                else:
                    # Load new image
                    loaded_image = bpy.data.images.load(self.filepath, check_existing=False)
                    print(f"[NANO BANANA] Loaded new reference: {loaded_image.name}")
                
                # Set as reference WITHOUT switching Image Editor
                props.reference_image = loaded_image
                
                self.report({'INFO'}, f"Loaded: {loaded_image.name}")
                return {'FINISHED'}
            else:
                self.report({'WARNING'}, "No file selected")
                return {'CANCELLED'}
                
        except Exception as e:
            self.report({'ERROR'}, f"Failed to load: {str(e)}")
            print(f"[NANO BANANA] Error loading reference: {e}")
            return {'CANCELLED'}


class NanoBananaOTUnlinkReferenceImage(Operator):
    """Remove reference image"""
    bl_idname = "nano_banana.unlink_reference_image"
    bl_label = "Remove Reference"
    bl_options = {'REGISTER'}
    
    def execute(self, context):
        props = context.window_manager.nano_banana_editor
        props.reference_image = None
        self.report({'INFO'}, "Reference removed")
        return {'FINISHED'}


def update_brush_settings(self, context):
    """Update brush settings when UI changes - apply to Tool Settings
    Compatible with Blender 4.x and 5.0+
    """
    try:
        ts = context.tool_settings
        paint = getattr(ts, 'image_paint', None)
        
        if paint:
            _setup_brush_compatibility(context, paint, self.brush_size, self.brush_color)
        
        # Force UI redraw
        if hasattr(context, 'screen') and context.screen:
            for area in context.screen.areas:
                if area.type == 'IMAGE_EDITOR':
                    area.tag_redraw()
        
    except Exception as e:
        import traceback
        print(f"[NANO BANANA] Brush update error: {e}")
        traceback.print_exc()


# Registration classes
classes = (
    *_sp.classes,            # SmartPointItem MUST be registered before ImageEditorProperties
    EditHistoryItem,
    ImageEditorProperties,
    NanoBananaPTImageEditor,
    NanoBananaCopyPrompt,
    NanoBananaOTApplyEdit,
    NanoBananaOTFinalizeComposite,
    NanoBananaOTRemoveBackground,
    NanoBananaOTUpscaleImage,
    NanoBananaOTConvertRenderResult,
    NanoBananaOTSwitchToPaint,
    NanoBananaOTApplyInpaint,
    NanoBananaOTLoadReferenceImage,
    NanoBananaOTUnlinkReferenceImage,
    NanoBananaOTRerenderImage,
    NanoBananaOTSaveVersion,
    NanoBananaOTLoadHistoryEdit,
)

def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    
    # Add properties to WindowManager (session persistence)
    bpy.types.WindowManager.nano_banana_editor = PointerProperty(type=ImageEditorProperties)

def unregister():
    # Remove GPU draw handler first
    _sp.remove_draw_handler()

    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    
    # Remove properties
    if hasattr(bpy.types.WindowManager, 'nano_banana_editor'):
        del bpy.types.WindowManager.nano_banana_editor
