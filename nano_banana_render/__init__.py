ADDON_VERSION = (2, 9, 6)

bl_info = {
    "name": "Nanode AI Render Engine",
    "blender": (4, 5, 0),  # Minimum version, supports up to 5.0+
    "category": "Render", 
    "version": ADDON_VERSION,
    "author": "Kovname",
    "description": "Generative Pipeline for Blender",
    "location": "Render Properties, Image Editor, and Nanode N-panel",
    "doc_url": "https://nanode.tech/",
    "tracker_url": "https://github.com/Kovname/nano-banana-render/issues",
}

# Build number — increment this for hotfix releases without changing bl_info["version"].
# The updater checks both version AND build number, so users get prompted even for same-version fixes.
BUILD_NUMBER = 20
# Blender version compatibility helpers
def get_blender_version():
    """Get Blender version as tuple (major, minor, patch)"""
    import bpy
    return bpy.app.version

def is_blender_5():
    """Check if running on Blender 5.0+"""
    import bpy
    return bpy.app.version >= (5, 0, 0)

import bpy
from bpy.app.handlers import persistent
from bpy.types import AddonPreferences
from bpy.props import StringProperty, BoolProperty, FloatProperty, EnumProperty

# Reload modules for development
if "bpy" in locals():
    import importlib
    if "log" in locals():
        importlib.reload(log)
    if "credentials" in locals():
        importlib.reload(credentials)
    if "auth_utils" in locals():
        importlib.reload(auth_utils)
    if "model_config" in locals():
        importlib.reload(model_config)
    if "ui_panel" in locals():
        importlib.reload(ui_panel)
    if "operators" in locals():
        importlib.reload(operators)
    if "depth_utils" in locals():
        importlib.reload(depth_utils)
    if "gemini_api" in locals():
        importlib.reload(gemini_api)
    if "threading_utils" in locals():
        importlib.reload(threading_utils)
    if "image_editor" in locals():
        importlib.reload(image_editor)
    if "video_director" in locals():
        importlib.reload(video_director)
    if "smart_points" in locals():
        importlib.reload(smart_points)
    if "image_edit_thread" in locals():
        importlib.reload(image_edit_thread)
    if "render_overlay" in locals():
        try:
            render_overlay.cleanup()
        except Exception:
            pass
        importlib.reload(render_overlay)
    if "render_engine" in locals():
        importlib.reload(render_engine)
    if "beta_api" in locals():
        importlib.reload(beta_api)
    if "texture_pipeline" in locals():
        importlib.reload(texture_pipeline)
    if "texture_operators" in locals():
        importlib.reload(texture_operators)
    if "updater" in locals():
        importlib.reload(updater)
    if "history_previews" in locals():
        try:
            history_previews.clear_previews()
        except Exception:
            pass
        importlib.reload(history_previews)

# Import our modules
from . import log
from . import credentials
from . import auth_utils
from . import model_config
from . import ui_panel
from . import operators
from . import depth_utils
from . import gemini_api
from . import threading_utils
from . import image_editor
from . import video_director
from . import smart_points
from . import image_edit_thread
from . import render_overlay
from . import render_engine
from . import beta_api
from . import texture_pipeline
from . import texture_operators
from . import updater
from . import history_previews

def get_hwid_stable() -> str:
    """Generate a stable 16-char Hardware ID hash (MachineGuid on Windows, MAC fallback)."""
    import hashlib
    import platform
    import uuid

    raw_id = ""
    if platform.system() == "Windows":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as key:
                guid, _ = winreg.QueryValueEx(key, "MachineGuid")
                if guid:
                    raw_id = str(guid).strip()
        except Exception:
            pass
    if not raw_id:
        raw_id = str(uuid.getnode())
    return hashlib.sha256(raw_id.encode('utf-8')).hexdigest()[:16]

_SYNCING_CONSENT = False


def _on_share_data_update(self, context):
    """Sync opt-in render sharing toggle to Nanode web account (non-blocking)."""
    if _SYNCING_CONSENT:
        return
    token = (getattr(self, "beta_token", "") or "").strip()
    if not auth_utils.is_nanode_token(token):
        return
    import threading
    share_val = bool(self.eu_format)
    threading.Thread(
        target=beta_api.sync_consent,
        args=(share_val,),
        daemon=True,
    ).start()


class NanoBananaPreferences(AddonPreferences):
    bl_idname = __name__

    beta_token: StringProperty(
        name="API Key",
        description="Nanode login token or personal Google AI Studio API key",
        default="",
        subtype='PASSWORD',
    )
    
    eu_format: BoolProperty(
        name="Share render inputs & outputs to improve Nanode (Opt-In)",
        description=(
            "Optional (OFF by default). When enabled, your viewport render, depth map, and result "
            "may be stored on Nanode servers to diagnose issues and improve quality. "
            "Synced with your Nanode web account. Leave unchecked for private no-store cloud rendering."
        ),
        default=False,
        update=_on_share_data_update,
    )

    enable_render_animation: BoolProperty(
        name="Render Preview Animation (60 FPS GPU)",
        description="Show the real-time depth-aware holographic halftone GPU overlay over Render Result while AI generates. Disable for minimal GPU load or a static preview.",
        default=True,
    )

    show_effect_tuning: BoolProperty(
        name="Shader Controls & Debug View",
        description="Expand live holographic halftone shader tuning parameters and debug views",
        default=False,
    )

    effect_debug_view: EnumProperty(
        name="Debug View",
        description="Switch shader visualization between Final, Smoothed Depth, Normals, and Effect Only",
        items=[
            ('FINAL', "Final", "Original render blended with holographic halftone wave"),
            ('SMOOTH_DEPTH', "Smoothed Depth", "Inspect bilateral-smoothed depth map & foreground bias"),
            ('NORMALS', "Normals", "Inspect wide-kernel 3D surface normals derived from depth"),
            ('EFFECT_ONLY', "Effect Only", "Isolated holographic halftone + chromatic dispersion layer"),
        ],
        default='FINAL',
    )

    effect_depth_blur_radius: FloatProperty(
        name="Depth Blur Radius",
        description="Edge-preserving bilateral/guided depth smoothing radius (smoothness of 3D volume)",
        default=6.0,
        min=0.0,
        max=20.0,
        step=50,
        precision=1,
    )

    effect_normal_strength: FloatProperty(
        name="Normal Strength",
        description="3D relief intensity of wide-kernel Scharr surface normals",
        default=2.4,
        min=0.2,
        max=8.0,
        step=10,
        precision=2,
    )

    effect_depth_warp: FloatProperty(
        name="Depth Warp",
        description="How strongly the holographic light wave bends around 3D objects and normals",
        default=0.75,
        min=0.0,
        max=2.5,
        step=5,
        precision=2,
    )

    effect_foreground_bias: FloatProperty(
        name="Foreground Bias",
        description="Depth threshold where the holographic highlight begins catching foreground objects",
        default=0.18,
        min=0.0,
        max=0.85,
        step=2,
        precision=2,
    )

    effect_dot_scale: FloatProperty(
        name="Dot Scale",
        description="Screen-pixel pitch of the fine diagonal micro-lens halftone dot matrix",
        default=4.2,
        min=2.5,
        max=12.0,
        step=15,
        precision=1,
    )

    effect_dispersion: FloatProperty(
        name="Dispersion",
        description="Prismatic R/G/B chromatic wave separation strength",
        default=0.65,
        min=0.0,
        max=2.0,
        step=5,
        precision=2,
    )

    effect_opacity: FloatProperty(
        name="Effect Opacity",
        description="Overall blend opacity of the highlight-safe Screen holographic layer",
        default=0.85,
        min=0.0,
        max=1.0,
        step=5,
        precision=2,
    )

    hwid: StringProperty(
        name="Hardware ID",
        default="",
        options={'HIDDEN'},
    )

    def _draw_account_box(self, layout, is_nanode, email, name):
        account_box = layout.box()
        account_box.label(text="Nanode Login", icon='USER')
        if not is_nanode:
            col = account_box.column(align=True)
            col.scale_y = 1.4
            col.operator("banana.google_login", text="Login with Google", icon='URL')
            return

        if email:
            account_box.label(text=email, icon='LINKED')
            if name:
                row = account_box.row()
                row.scale_y = 0.7
                row.label(text=f"     {name}")
        else:
            account_box.label(text="Nanode Account", icon='LINKED')

        row = account_box.row(align=True)
        row.operator("banana.refresh_balance", text="Refresh Balance", icon='FILE_REFRESH')
        row.operator("banana.google_login", text="Reconnect Google", icon='URL')
        row.operator("banana.logout", text="Log Out", icon='PANEL_CLOSE')
        row = account_box.row()
        row.scale_y = 1.2
        row.operator("banana.open_store", text="Buy More Credits", icon='PLUS')

    def _draw_api_key_box(self, layout, is_nanode, is_personal_google):
        advanced_box = layout.box()
        advanced_box.label(text="Personal API Key", icon='PREFERENCES')
        if is_personal_google:
            advanced_box.label(text="Advanced local mode active", icon='LINKED')
            row = advanced_box.row(align=True)
            row.prop(self, "beta_token", text="Google API Key")
            row.operator("banana.logout", text="", icon='X')
        elif is_nanode:
            advanced_box.label(text="Nanode credits are active. Your Nanode key is hidden.", icon='INFO')
        else:
            advanced_box.label(text="Optional: use your own Google key without Nanode credits.", icon='INFO')
            advanced_box.prop(self, "beta_token", text="Google API Key")

    def _draw_interface_box(self, layout):
        ui_box = layout.box()
        ui_box.label(text="Interface & Performance:", icon='SHADERFX')
        ui_box.prop(self, "enable_render_animation")
        if not self.enable_render_animation:
            return
        toggle_icon = 'TRIA_DOWN' if self.show_effect_tuning else 'TRIA_RIGHT'
        ui_box.prop(self, "show_effect_tuning", icon=toggle_icon, emboss=False)
        if not self.show_effect_tuning:
            return
        tune = ui_box.box()
        tune.prop(self, "effect_debug_view", text="Debug View")
        col = tune.column(align=True)
        col.prop(self, "effect_depth_blur_radius", slider=True)
        col.prop(self, "effect_normal_strength", slider=True)
        col.prop(self, "effect_depth_warp", slider=True)
        col.prop(self, "effect_foreground_bias", slider=True)
        col.prop(self, "effect_dot_scale", slider=True)
        col.prop(self, "effect_dispersion", slider=True)
        col.prop(self, "effect_opacity", slider=True)

    def _draw_privacy_box(self, layout, is_nanode):
        privacy_box = layout.box()
        privacy_box.label(text="Cloud Data & Privacy (Opt-In):", icon='LOCKED')
        col = privacy_box.column(align=True)
        col.scale_y = 0.85
        col.label(text="Cloud renders transmit your viewport/Eevee image, depth map,")
        col.label(text="and prompt to api.nanode.tech / Google Gemini (.blend is never sent).")
        col.label(text="Server-side storage of renders is OFF by default (strict opt-in).")
        privacy_box.prop(self, "eu_format")
        if is_nanode:
            privacy_box.operator("banana.open_consent", text="Review Terms & Privacy Consent", icon='URL')

    # Account info display — show email on logged-in state
    def draw(self, context):
        layout = self.layout
        token = self.beta_token.strip()
        is_nanode = auth_utils.is_nanode_token(token)
        is_personal_google = auth_utils.is_google_api_key(token)
        email = credentials.get_user_email()
        name = credentials.get_user_name()

        self._draw_account_box(layout, is_nanode, email, name)
        self._draw_api_key_box(layout, is_nanode, is_personal_google)
        self._draw_interface_box(layout)
        self._draw_privacy_box(layout, is_nanode)


# Registration - Core classes first
core_classes = (
    NanoBananaPreferences,
    ui_panel.GeminiRenderHistoryItem,
    ui_panel.GeminiRenderProperties,
    ui_panel.BananaPTRenderPanel,
    ui_panel.BananaPTPrompt,
    ui_panel.BananaPTRenderMode,
    ui_panel.BananaPTOmniEngine,
    ui_panel.BananaPTOmniPrompt,
    ui_panel.BananaPTOmniSettings,
    ui_panel.BananaPTOmniStyleReference,
    ui_panel.BananaPTOmniHistory,
    ui_panel.BananaPTMist,
    ui_panel.BananaPTStyleReference,
    ui_panel.BananaPTHistoryPanel,
    operators.GeminiOTAIRender,
    operators.GeminiOTStopRender,
    operators.GeminiOTLoadHistory,
    operators.GeminiOTDeleteHistory,
    operators.GeminiOTUseHistoryPrompt,
    operators.GeminiOTUseHistoryStyle,
    operators.GeminiOTUseHistoryBoth,
    operators.GeminiOTHistoryContextMenu,
    operators.GeminiOTOpenHistoryImage,
    operators.GeminiOTLoadImageAsReference,
    operators.GeminiOTOpenApiKeyUrl,
    operators.GeminiOTValidateApiKey,
    operators.GeminiOTOpenPreferences,
    operators.BananaOTSendFeedback,
    operators.BananaOTOpenConsent,
    operators.BananaOTReportRenderIssue,
    operators.BananaOTRateGeneration,
    operators.BananaOTRefreshBalance,
    operators.BananaOTToggleFeedback,
    operators.BananaOTGoogleLogin,
    operators.BananaOTLogout,
    operators.BananaOTOpenStore,
    operators.BananaOTShowNoCreditsPopup,
    ui_panel.BananaPTTexturingNpanel,
    texture_operators.BananaOTInitTexCameras,
    texture_operators.BananaOTUpdateTexCameras,
    texture_operators.BananaOTPreviewTexCamera,
    texture_operators.BananaOTTextureDraft,
    texture_operators.BananaOTTextureEnhance,
    texture_operators.BananaOTCleanupTex,
    texture_operators.BananaOTClearTexReference,
    texture_operators.BananaOTLoadTexReference,
    updater.NanodeOTInstallUpdate,
    updater.NanodeOTUpdateDialog,
)

# All core classes combined
classes = core_classes


@persistent
def _nanode_load_post(_dummy):
    try:
        render_overlay.cleanup()
        render_engine.reset_runtime_state()
        video_director.reset_runtime_state()
    except Exception as e:
        print(f"[NANO BANANA] Could not reset runtime after file load: {e}")

    try:
        threading_utils.reset_main_thread_timer_state()
    except Exception:
        pass

    try:
        credentials.restore_credentials_on_startup()
    except Exception as e:
        print(f"[NANO BANANA] Could not restore credentials after file load: {e}")

    for scene in bpy.data.scenes:
        if not hasattr(scene, "gemini_render"):
            continue
        props = scene.gemini_render
        props.is_rendering = False
        if props.status_text.startswith(("Starting", "Rendering")):
            props.status_text = "Ready"

    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            area.tag_redraw()

    def _resume_video_jobs():
        try:
            video_director.resume_pending_jobs()
        except Exception as e:
            print(f"[NANODE VIDEO] Could not resume pending jobs: {e}")
        return None

    bpy.app.timers.register(_resume_video_jobs, first_interval=0.5)


def register():
    # Register render engine first
    try:
        render_engine.register()
        print("[NANO BANANA] Render engine registered")
    except Exception as e:
        print(f"Error registering render engine: {e}")
    
    # Register core classes
    for cls in core_classes:
        try:
            bpy.utils.register_class(cls)
        except Exception as e:
            print(f"Error registering core class {cls}: {e}")
    
    # Init history previews gallery
    history_previews.init_previews()

    # Add properties before modules that draw/use them
    if not hasattr(bpy.types.Scene, 'gemini_render'):
        bpy.types.Scene.gemini_render = bpy.props.PointerProperty(type=ui_panel.GeminiRenderProperties)

    if not hasattr(bpy.types.WindowManager, 'history_menu_index'):
        bpy.types.WindowManager.history_menu_index = bpy.props.IntProperty(
            name="History Menu Index",
            description="Index for history context menu",
            default=0
        )
    
    # Register Image Editor module
    try:
        image_editor.register()
        print("[NANO BANANA] Image Editor panel registered")
    except Exception as e:
        print(f"Warning: Could not register Image Editor: {e}")

    try:
        video_director.register()
        print("[NANO BANANA] Video Director panel registered")
    except Exception as e:
        print(f"Warning: Could not register Video Director: {e}")

    if _nanode_load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_nanode_load_post)
    
    # Restore saved credentials on startup
    try:
        credentials.restore_credentials_on_startup()
    except Exception as e:
        print(f"[NANO BANANA] Could not restore credentials: {e}")

    # Auto-Updater
    bpy.types.WindowManager.nanode_update_version = StringProperty(default="")
    import threading
    t = threading.Thread(target=updater.check_updates_in_background, args=(ADDON_VERSION, BUILD_NUMBER), daemon=True)
    t.start()
    if not bpy.app.timers.is_registered(updater.update_poll_timer):
        bpy.app.timers.register(updater.update_poll_timer, first_interval=3.0)

def unregister():
    if _nanode_load_post in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_nanode_load_post)

    # Clear history previews gallery
    history_previews.clear_previews()

    # Unregister render engine & GPU overlay
    try:
        render_overlay.cleanup()
    except Exception:
        pass
    try:
        render_engine.unregister()
    except Exception:
        pass
    
    # Stop any background threads
    try:
        threading_utils.stop_thread_manager()
    except Exception:
        pass
        
    if bpy.app.timers.is_registered(updater.update_poll_timer):
        bpy.app.timers.unregister(updater.update_poll_timer)
    
    # Unregister Image Editor module
    try:
        image_editor.unregister()
    except Exception:
        pass

    try:
        video_director.unregister()
    except Exception:
        pass
    
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    
    # Remove properties from scene
    if hasattr(bpy.types.Scene, 'gemini_render'):
        del bpy.types.Scene.gemini_render
    
    # Remove properties from window manager
    if hasattr(bpy.types.WindowManager, 'history_menu_index'):
        del bpy.types.WindowManager.history_menu_index

if __name__ == "__main__":
    register()
