import bpy
import os
import tempfile

_MIST_OVERLAY_ATTRS = (
    'show_overlays',
    'show_floor',
    'show_axis_x',
    'show_axis_y',
    'show_axis_z',
    'show_text',
    'show_stats',
    'show_cursor',
    'show_object_origins',
    'show_relationship_lines',
)


def _set_attr_if_present(obj, attr: str, value) -> None:
    if value is not None and hasattr(obj, attr):
        setattr(obj, attr, value)


def _apply_non_none_attrs(target, attr_values) -> None:
    for attr, value in attr_values:
        if value is not None:
            setattr(target, attr, value)


class DepthRenderError(Exception):
    """Custom exception for depth rendering errors"""

class DepthRenderer:
    """Handles depth map rendering and normalization"""
    
    def __init__(self):
        self.temp_files = []
        self.temp_dirs = []  # Track temporary directories too
    
    def cleanup_temp_files(self):
        """Clean up temporary files AND directories completely"""
        print("[GEMINI] Starting cleanup of temporary files and directories...")
        
        # Clean up individual files
        files_cleaned = 0
        for filepath in self.temp_files:
            try:
                if os.path.exists(filepath):
                    os.remove(filepath)
                    files_cleaned += 1
                    print(f"[GEMINI] Removed temp file: {os.path.basename(filepath)}")
            except Exception as e:
                print(f"[GEMINI] Could not remove temp file {filepath}: {e}")
        
        # Clean up temporary directories (with all contents)
        dirs_cleaned = 0
        for temp_dir in self.temp_dirs:
            try:
                if os.path.exists(temp_dir):
                    import shutil
                    shutil.rmtree(temp_dir)
                    dirs_cleaned += 1
                    print(f"[GEMINI] Removed temp directory: {os.path.basename(temp_dir)}")
            except Exception as e:
                print(f"[GEMINI] Could not remove temp directory {temp_dir}: {e}")
        
        # Clear tracking lists
        self.temp_files.clear()
        self.temp_dirs.clear()
        
        print(f"[GEMINI] Cleanup completed: {files_cleaned} files, {dirs_cleaned} directories removed")
    
    
    def validate_scene(self, scene) -> None:
        """Validate scene is ready for rendering"""
        # Check camera
        if not scene.camera:
            raise DepthRenderError("No active camera found. Please add a camera to the scene.")
        
        # Check objects
        visible_objects = [obj for obj in scene.objects if obj.visible_get()]
        if len(visible_objects) == 0:
            raise DepthRenderError("No visible objects found. Please add some objects to the scene.")
        
        # Check render engine supports Z pass
        if scene.render.engine not in ['CYCLES', 'BLENDER_EEVEE', 'BLENDER_EEVEE_NEXT']:
            print(f"Warning: Render engine {scene.render.engine} may not support depth pass properly")

    def _configure_world_mist(self, scene, mist_start: float, mist_depth: float, mist_falloff: str) -> dict:
        """Ensure scene world exists, apply mist settings, and return previous settings."""
        world = scene.world
        if world is None:
            world = bpy.data.worlds.new("TempWorld")
            scene.world = world
            print("[GEMINI] Created temporary world")

        if hasattr(world, 'mist_settings') and world.mist_settings:
            mist_settings = world.mist_settings
            backup = {
                'use_mist': getattr(mist_settings, 'use_mist', False),
                'start': getattr(mist_settings, 'start', 5.0),
                'depth': getattr(mist_settings, 'depth', 25.0),
                'falloff': getattr(mist_settings, 'falloff', 'QUADRATIC'),
            }
            mist_settings.use_mist = True
            mist_settings.start = mist_start
            mist_settings.depth = mist_depth
            mist_settings.falloff = mist_falloff
            print(f"[GEMINI] Mist settings (4.5+ API): start={mist_settings.start}m, depth={mist_settings.depth}m, falloff={mist_falloff}")
            return backup

        backup = {
            'use_mist': getattr(world, 'use_mist', False),
            'start': getattr(world, 'mist_start', 5.0),
            'depth': getattr(world, 'mist_depth', 25.0),
            'falloff': getattr(world, 'mist_falloff', 'QUADRATIC'),
        }
        _apply_non_none_attrs(
            world,
            (
                ('use_mist', True),
                ('mist_start', mist_start),
                ('mist_depth', mist_depth),
                ('mist_falloff', mist_falloff),
            ),
        )
        print(f"[GEMINI] Mist settings (legacy API): start={mist_start}m, depth={mist_depth}m, falloff={mist_falloff}")
        return backup

    def _restore_world_mist(self, scene, mist_backup: dict) -> None:
        """Restore original world mist settings (Blender 4.5+ and legacy API)."""
        world = scene.world
        if not world or not mist_backup:
            return
        if hasattr(world, 'mist_settings') and world.mist_settings:
            _apply_non_none_attrs(
                world.mist_settings,
                (
                    ('use_mist', mist_backup.get('use_mist')),
                    ('start', mist_backup.get('start')),
                    ('depth', mist_backup.get('depth')),
                    ('falloff', mist_backup.get('falloff')),
                ),
            )
            return
        try:
            _apply_non_none_attrs(
                world,
                (
                    ('use_mist', mist_backup.get('use_mist')),
                    ('mist_start', mist_backup.get('start')),
                    ('mist_depth', mist_backup.get('depth')),
                    ('mist_falloff', mist_backup.get('falloff')),
                ),
            )
        except AttributeError:
            pass  # Legacy API not available in modern Blender

    def _select_mist_render_engine(self, scene) -> str:
        """Select a compatible render engine for Mist Pass capture."""
        for engine in ('BLENDER_EEVEE_NEXT', 'BLENDER_EEVEE', 'CYCLES', 'BLENDER_WORKBENCH'):
            try:
                scene.render.engine = engine
                print(f"[GEMINI] Using render engine: {engine}")
                return engine
            except TypeError:
                continue
        raise DepthRenderError("No compatible render engine found")

    def _configure_mist_view_layer(self, scene) -> tuple[bool, bool]:
        """Enable Mist pass and disable Combined pass on the active view layer."""
        view_layer = self._get_active_view_layer(scene)
        if not view_layer:
            print("[GEMINI] Warning: No view layer found, continuing without mist pass")
            return False, True

        original_use_pass_mist = getattr(view_layer, 'use_pass_mist', False)
        original_use_pass_combined = getattr(view_layer, 'use_pass_combined', True)
        if hasattr(view_layer, 'use_pass_mist'):
            view_layer.use_pass_mist = True
            print("[GEMINI] Mist pass enabled in view layer")
            if hasattr(view_layer, 'use_pass_combined'):
                view_layer.use_pass_combined = False
                print("[GEMINI] Combined pass disabled - pure mist only")
        else:
            print("[GEMINI] Warning: View layer found but no mist pass support")
        return original_use_pass_mist, original_use_pass_combined

    def _restore_mist_view_layer(self, scene, orig_mist, orig_combined) -> None:
        """Restore Mist/Combined pass flags on the active view layer."""
        view_layer = self._get_active_view_layer(scene)
        if not view_layer:
            return
        try:
            _set_attr_if_present(view_layer, 'use_pass_mist', orig_mist)
            _set_attr_if_present(view_layer, 'use_pass_combined', orig_combined)
        except Exception:
            pass

    def _find_3d_viewport(self, missing_area_msg: str, log_missing_area: bool = False):
        """Locate the first open VIEW_3D window, screen, area, and space_data."""
        for window in bpy.context.window_manager.windows:
            for area in window.screen.areas:
                if area.type == 'VIEW_3D':
                    space_data = next((s for s in area.spaces if s.type == 'VIEW_3D'), None)
                    return window, window.screen, area, space_data
        if log_missing_area:
            print("[GEMINI] No 3D viewport found, creating temporary context")
        raise DepthRenderError(missing_area_msg)

    def _capture_render_output_state(self, scene) -> dict:
        """Snapshot scene render filepath and image format settings."""
        img_settings = scene.render.image_settings
        return {
            'filepath': scene.render.filepath,
            'media_type': getattr(img_settings, 'media_type', None),
            'file_format': img_settings.file_format,
            'color_mode': img_settings.color_mode,
            'color_depth': img_settings.color_depth,
        }

    def _restore_render_output_state(self, scene, state: dict) -> None:
        """Restore previously snapshotted render filepath and image format settings."""
        scene.render.filepath = state['filepath']
        img_settings = scene.render.image_settings
        if state['media_type'] is not None and hasattr(img_settings, 'media_type'):
            try:
                img_settings.media_type = state['media_type']
            except TypeError:
                pass
        for attr in ('file_format', 'color_mode', 'color_depth'):
            try:
                setattr(img_settings, attr, state[attr])
            except TypeError:
                pass

    def _resolve_rendered_output_path(self, expected_path: str, glob_pattern: str, missing_error: str) -> str:
        """Return expected render output path or first numbered glob match."""
        if os.path.exists(expected_path):
            return expected_path
        import glob
        matches = glob.glob(glob_pattern)
        if matches:
            return matches[0]
        raise DepthRenderError(missing_error)

    def _capture_mist_viewport_state(self, space_data, viewport_area) -> dict:
        """Snapshot viewport shading, overlays, gizmos, and camera perspective before mist capture."""
        overlay = space_data.overlay
        has_window_region = any(r.type == 'WINDOW' for r in viewport_area.regions)
        view_perspective = (
            space_data.region_3d.view_perspective
            if has_window_region and space_data.region_3d
            else None
        )
        return {
            'shading_type': space_data.shading.type,
            'render_pass': getattr(space_data.shading, 'render_pass', None),
            'use_scene_world': getattr(space_data.shading, 'use_scene_world', None),
            'overlays': {key: getattr(overlay, key, None) for key in _MIST_OVERLAY_ATTRS},
            'show_gizmo': getattr(space_data, 'show_gizmo', None),
            'show_gizmo_navigate': getattr(space_data, 'show_gizmo_navigate', None),
            'view_perspective': view_perspective,
        }

    def _apply_mist_viewport_state(self, space_data) -> None:
        """Configure viewport for clean camera-view Material/Mist capture without overlays."""
        if space_data.region_3d:
            space_data.region_3d.view_perspective = 'CAMERA'
            print("[GEMINI] Switched viewport to CAMERA VIEW")

        space_data.shading.type = 'MATERIAL'
        if hasattr(space_data.shading, 'render_pass'):
            space_data.shading.render_pass = 'MIST'
            print("[GEMINI] Set viewport render_pass to MIST!")
        else:
            print("[GEMINI] WARNING: render_pass not available in shading")

        if hasattr(space_data.shading, 'use_scene_world'):
            space_data.shading.use_scene_world = True
            print("[GEMINI] Enabled use_scene_world for mist")

        overlay = space_data.overlay
        if hasattr(overlay, 'show_overlays'):
            overlay.show_overlays = False
            print("[GEMINI] DISABLED all overlays")
        if hasattr(space_data, 'show_gizmo'):
            space_data.show_gizmo = False
            print("[GEMINI] DISABLED gizmos")
        if hasattr(space_data, 'show_gizmo_navigate'):
            space_data.show_gizmo_navigate = False
            print("[GEMINI] DISABLED gizmo navigate")

        print("[GEMINI] Viewport configured for clean camera mist rendering (no overlays)")

    def _restore_overlay_attrs(self, overlay, overlays: dict) -> None:
        if not overlay or not overlays:
            return
        for key, value in overlays.items():
            if value is not None and hasattr(overlay, key):
                try:
                    setattr(overlay, key, value)
                except Exception:
                    pass

    def _restore_mist_viewport_state(self, space_data, state: dict) -> None:
        """Restore viewport settings saved by _capture_mist_viewport_state."""
        try:
            shading = space_data.shading
            # Restore render pass FIRST (before changing shading type)
            _set_attr_if_present(shading, 'render_pass', state['render_pass'])
            if state['shading_type']:
                shading.type = state['shading_type']
            _set_attr_if_present(shading, 'use_scene_world', state['use_scene_world'])
            self._restore_overlay_attrs(space_data.overlay, state['overlays'])
            _set_attr_if_present(space_data, 'show_gizmo', state['show_gizmo'])
            _set_attr_if_present(space_data, 'show_gizmo_navigate', state['show_gizmo_navigate'])
            if state['view_perspective'] is not None and space_data.region_3d:
                space_data.region_3d.view_perspective = state['view_perspective']
            print("[GEMINI] Viewport settings restored (overlays, gizmos, camera view)")
        except Exception as e:
            print(f"[GEMINI] Error restoring viewport: {e}")

    def _detect_available_eevee(self) -> str:
        """Detect Blender's active Eevee engine identifier across 4.x/5.x."""
        for engine in ('BLENDER_EEVEE_NEXT', 'BLENDER_EEVEE'):
            try:
                enum_ids = [e.identifier for e in bpy.types.RenderSettings.bl_rna.properties['engine'].enum_items]
                if engine in enum_ids:
                    return engine
            except Exception:
                continue
        return 'BLENDER_EEVEE'

    def _ensure_min_samples(self, settings, attr: str, min_samples: int, log_msg: str):
        if not hasattr(settings, attr):
            return None
        original = getattr(settings, attr)
        if original < min_samples:
            setattr(settings, attr, min_samples)
            print(f"[GEMINI] {log_msg}")
        return original

    def _configure_regular_render_engine(self, scene):
        """Ensure Cycles/Eevee is active with at least 64 samples; return original sample count."""
        if scene.render.engine == 'CYCLES':
            print("[GEMINI] Using CYCLES (current engine)")
            return self._ensure_min_samples(scene.cycles, 'samples', 64, "Increased Cycles samples to 64 for quality")
        if scene.render.engine in ('BLENDER_EEVEE_NEXT', 'BLENDER_EEVEE'):
            print(f"[GEMINI] Using {scene.render.engine} (current engine)")
            return self._ensure_min_samples(scene.eevee, 'taa_render_samples', 64, "Increased Eevee samples to 64 for quality")

        available_eevee = self._detect_available_eevee()
        scene.render.engine = available_eevee
        print(f"[GEMINI] Switched to {available_eevee}")
        return self._ensure_min_samples(scene.eevee, 'taa_render_samples', 64, "Set Eevee samples to 64 for quality")

    def _configure_regular_render_output(self, scene, render_path: str, transparent_background: bool) -> None:
        """Configure PNG output and Standard view transform for viewport-like regular render."""
        scene.render.filepath = render_path
        img_settings = scene.render.image_settings
        if hasattr(img_settings, 'media_type'):
            img_settings.media_type = 'IMAGE'
        img_settings.file_format = 'PNG'
        if transparent_background:
            scene.render.film_transparent = True
            img_settings.color_mode = 'RGBA'
        else:
            img_settings.color_mode = 'RGB'  # RGB without alpha - like viewport
        img_settings.color_depth = '8'  # Standard 8-bit color
        img_settings.compression = 15  # PNG compression

        scene.view_settings.view_transform = 'Standard'
        scene.view_settings.look = 'None'

    def _capture_eevee_viewport_state(self, space_data, viewport_area) -> dict:
        overlay = space_data.overlay
        has_window_region = any(r.type == 'WINDOW' for r in viewport_area.regions)
        view_perspective = (
            space_data.region_3d.view_perspective
            if has_window_region and space_data.region_3d
            else None
        )
        return {
            'shading_type': space_data.shading.type,
            'use_scene_lights': getattr(space_data.shading, 'use_scene_lights', None),
            'use_scene_world': getattr(space_data.shading, 'use_scene_world', None),
            'render_pass': getattr(space_data.shading, 'render_pass', None),
            'show_overlays': getattr(overlay, 'show_overlays', None),
            'show_gizmo': getattr(space_data, 'show_gizmo', None),
            'view_perspective': view_perspective,
        }

    def _apply_eevee_viewport_state(self, space_data, transparent_background: bool) -> None:
        if space_data.region_3d:
            space_data.region_3d.view_perspective = 'CAMERA'
        # RENDERED respects film_transparent reliably
        space_data.shading.type = 'RENDERED' if transparent_background else 'MATERIAL'
        _set_attr_if_present(space_data.shading, 'use_scene_lights', True)
        _set_attr_if_present(space_data.shading, 'use_scene_world', True)
        _set_attr_if_present(space_data.shading, 'render_pass', 'COMBINED')
        _set_attr_if_present(space_data.overlay, 'show_overlays', False)
        _set_attr_if_present(space_data, 'show_gizmo', False)

    def _restore_eevee_viewport_state(self, space_data, state: dict) -> None:
        if state['shading_type']:
            space_data.shading.type = state['shading_type']
        _set_attr_if_present(space_data.shading, 'use_scene_lights', state['use_scene_lights'])
        _set_attr_if_present(space_data.shading, 'use_scene_world', state['use_scene_world'])
        _set_attr_if_present(space_data.shading, 'render_pass', state['render_pass'])
        _set_attr_if_present(space_data.overlay, 'show_overlays', state['show_overlays'])
        _set_attr_if_present(space_data, 'show_gizmo', state['show_gizmo'])
        if state['view_perspective'] is not None and space_data.region_3d:
            space_data.region_3d.view_perspective = state['view_perspective']

    def _execute_regular_viewport_render(self, scene, transparent_background: bool) -> None:
        viewport_window, viewport_screen, viewport_area, space_data = self._find_3d_viewport(
            "No 3D viewport found for Eevee rendering"
        )
        viewport_state = self._capture_eevee_viewport_state(space_data, viewport_area)
        try:
            self._apply_eevee_viewport_state(space_data, transparent_background)
            override_context = {
                'window': viewport_window,
                'screen': viewport_screen,
                'scene': scene,
                'area': viewport_area,
                'region': viewport_area.regions[-1],
                'space_data': space_data,
            }
            with bpy.context.temp_override(**override_context):
                result = bpy.ops.render.opengl(write_still=True)
                print(f"[GEMINI] OpenGL EEVEE render result: {result}")
        finally:
            self._restore_eevee_viewport_state(space_data, viewport_state)

    def _restore_render_samples(self, scene, original_samples) -> None:
        if original_samples is None:
            return
        if scene.render.engine == 'CYCLES' and hasattr(scene.cycles, 'samples'):
            scene.cycles.samples = original_samples
        elif hasattr(scene.eevee, 'taa_render_samples'):
            scene.eevee.taa_render_samples = original_samples
    
    def render_depth_map_mist(self, scene, mist_start: float = 5.0, mist_depth: float = 25.0, mist_falloff: str = 'LINEAR') -> str:
        """
        Fast depth map generation using viewport render with Mist Pass - REAL depth info!
        """
        try:
            # Validate scene
            self.validate_scene(scene)
            print("[GEMINI] Scene validation passed")
            
            # Create temporary directory for output
            temp_dir = tempfile.mkdtemp(prefix="gemini_depth_mist_")
            depth_path = os.path.join(temp_dir, "mist_depth.png")
            self.temp_files.append(depth_path)
            self.temp_dirs.append(temp_dir)  # Track directory for cleanup
            print(f"[GEMINI] Created temp directory: {temp_dir}")
            
            # Store original settings to restore later
            original_render_engine = scene.render.engine
            original_use_nodes = scene.use_nodes
            mist_backup = {}
            original_use_pass_mist = None
            original_use_pass_combined = None
            
            try:
                print("[GEMINI] Setting up Mist Pass for depth rendering...")
                mist_backup = self._configure_world_mist(scene, mist_start, mist_depth, mist_falloff)
                selected_engine = self._select_mist_render_engine(scene)
                original_use_pass_mist, original_use_pass_combined = self._configure_mist_view_layer(scene)
                
                # Use VIEWPORT render with mist shading for accurate depth
                return self._render_viewport_mist(scene, temp_dir, selected_engine, mist_falloff)
                
            finally:
                self._restore_world_mist(scene, mist_backup)
                self._restore_mist_view_layer(scene, original_use_pass_mist, original_use_pass_combined)
                if original_use_nodes is not None:
                    scene.use_nodes = original_use_nodes
                scene.render.engine = original_render_engine
                print("[GEMINI] World and render settings restored")
                
        except Exception as e:
            print(f"[GEMINI] Mist depth render error: {str(e)}")
            # CRITICAL: Only cleanup on error!
            self.cleanup_temp_files()
            if isinstance(e, DepthRenderError):
                raise
            raise DepthRenderError(f"Failed to render mist depth map: {str(e)}") from e
    
    def _get_active_view_layer(self, scene):
        """Get active view layer with fallback for different Blender versions."""
        
        # Method 1: Try context (preferred in 4.5+)
        try:
            if bpy.context.view_layer and bpy.context.view_layer.name in scene.view_layers:
                return bpy.context.view_layer
        except Exception:
            pass
            
        # Method 2: Try scene.view_layers.active (older versions)
        try:
            if hasattr(scene.view_layers, 'active') and scene.view_layers.active:
                return scene.view_layers.active
        except Exception:
            pass
            
        # Method 3: Get first view layer as fallback
        try:
            if len(scene.view_layers) > 0:
                return scene.view_layers[0]  # Default view layer
        except Exception:
            pass
            
        # Method 4: Create view layer if none exist (extreme fallback)
        print("[GEMINI] Warning: No view layer found, using scene fallback")
        return None
    

    def _render_viewport_mist(self, scene, temp_dir: str, _render_engine: str, _mist_falloff: str = 'LINEAR') -> str:
        """Render VIEWPORT with mist shading from camera - accurate depth like in viewport"""
        try:
            print("[GEMINI] Setting up VIEWPORT mist render from camera...")
            
            output_state = self._capture_render_output_state(scene)
            space_data = None
            viewport_state = None
            
            mist_output_path = os.path.join(temp_dir, "viewport_mist.png")
            if temp_dir not in self.temp_dirs:
                self.temp_dirs.append(temp_dir)
            self.temp_files.append(mist_output_path)
            
            try:
                viewport_window, viewport_screen, viewport_area, space_data = self._find_3d_viewport(
                    "No 3D viewport available for mist render",
                    log_missing_area=True,
                )
                if not space_data:
                    raise DepthRenderError("Cannot access viewport settings")
                
                viewport_state = self._capture_mist_viewport_state(space_data, viewport_area)
                print(f"[GEMINI] Original viewport shading: {viewport_state['shading_type']}")
                self._apply_mist_viewport_state(space_data)
                
                # Set render output
                scene.render.filepath = mist_output_path
                if hasattr(scene.render.image_settings, 'media_type'):
                    scene.render.image_settings.media_type = 'IMAGE'
                scene.render.image_settings.file_format = 'PNG'
                scene.render.image_settings.color_mode = 'BW'
                scene.render.image_settings.color_depth = '16'
                
                print("[GEMINI] Starting viewport render with mist from camera...")
                
                override_context = {
                    'window': viewport_window,
                    'screen': viewport_screen,
                    'scene': scene,
                    'area': viewport_area,
                    'region': viewport_area.regions[-1],
                    'space_data': space_data,
                }
                
                with bpy.context.temp_override(**override_context):
                    result = bpy.ops.render.opengl(write_still=True)
                    print(f"[GEMINI] OpenGL mist render result: {result}")
                
                print("[GEMINI] Viewport mist render completed")
                
                actual_path = self._resolve_rendered_output_path(
                    mist_output_path,
                    os.path.join(temp_dir, "viewport_mist*.png"),
                    "Viewport mist output not found after render",
                )
                print(f"[GEMINI] Viewport mist saved: {actual_path}")
                return actual_path
            
            finally:
                if space_data and viewport_state is not None:
                    self._restore_mist_viewport_state(space_data, viewport_state)
                self._restore_render_output_state(scene, output_state)
                
        except Exception as e:
            raise DepthRenderError(f"Viewport mist render failed: {str(e)}") from e
    

    def render_regular_eevee(self, scene, transparent_background: bool = False) -> str:
        """
        Render using regular Eevee/Cycles - preserves colors, textures, lighting.
        When transparent_background=True, enables film_transparent and captures RGBA PNG.
        Returns path to rendered image.
        """
        try:
            self.validate_scene(scene)
            print("[GEMINI] Scene validation passed for regular render")
            
            temp_dir = tempfile.mkdtemp(prefix="gemini_regular_render_")
            render_path = os.path.join(temp_dir, "regular_render.png")
            self.temp_files.append(render_path)
            self.temp_dirs.append(temp_dir)
            print(f"[GEMINI] Created temp directory: {temp_dir}")
            
            output_state = self._capture_render_output_state(scene)
            original_film_transparent = getattr(scene.render, 'film_transparent', False)
            original_engine = scene.render.engine
            original_samples = None
            
            original_view_transform = scene.view_settings.view_transform
            original_look = scene.view_settings.look
            original_exposure = scene.view_settings.exposure
            original_gamma = scene.view_settings.gamma
            
            try:
                print("[GEMINI] Setting up regular render...")
                original_samples = self._configure_regular_render_engine(scene)
                self._configure_regular_render_output(scene, render_path, transparent_background)
                
                print(f"[GEMINI] Render settings: {scene.render.engine}, color_mode={scene.render.image_settings.color_mode}, film_transparent={getattr(scene.render, 'film_transparent', False)}, view_transform=Standard, resolution={scene.render.resolution_x}x{scene.render.resolution_y}")
                print(f"[GEMINI] Resolution: {scene.render.resolution_x}x{scene.render.resolution_y} @ {scene.render.resolution_percentage}%")
                print("[GEMINI] Starting regular Eevee viewport render...")
                
                self._execute_regular_viewport_render(scene, transparent_background)
                print(f"[GEMINI] Regular viewport render completed: {render_path}")
                
                render_path = self._resolve_rendered_output_path(
                    render_path,
                    render_path.replace('.png', '*.png'),
                    "Render file not created.",
                )
                print(f"[GEMINI] Render file size: {os.path.getsize(render_path)} bytes")
                return render_path
                
            finally:
                self._restore_render_output_state(scene, output_state)
                if hasattr(scene.render, 'film_transparent'):
                    scene.render.film_transparent = original_film_transparent
                scene.render.engine = original_engine
                scene.view_settings.view_transform = original_view_transform
                scene.view_settings.look = original_look
                scene.view_settings.exposure = original_exposure
                scene.view_settings.gamma = original_gamma
                self._restore_render_samples(scene, original_samples)
                print("[GEMINI] Restored original render settings and color management")
                
        except Exception as e:
            raise DepthRenderError(f"Regular render failed: {str(e)}") from e

    def _compute_auto_mist_range(self, scene, fallback_start: float, fallback_depth: float) -> tuple[float, float]:
        """Estimate tight camera-space Z range for visible meshes so Eevee overlay depth never clips."""
        try:
            from mathutils import Vector

            cam = getattr(scene, "camera", None)
            if cam is None:
                return fallback_start, fallback_depth
            cam_inv = cam.matrix_world.inverted()
            z_vals = []
            for obj in scene.objects:
                if obj.type not in {"MESH", "CURVE", "SURFACE", "FONT", "META"}:
                    continue
                if obj.hide_render or obj.hide_viewport:
                    continue
                mw = obj.matrix_world
                for corner in obj.bound_box:
                    cam_pt = cam_inv @ (mw @ Vector(corner))
                    depth_z = -float(cam_pt.z)
                    if depth_z > 0.02:
                        z_vals.append(depth_z)
            if len(z_vals) < 2:
                return fallback_start, fallback_depth
            z_min = min(z_vals)
            z_max = max(z_vals)
            if z_max - z_min < 0.1:
                return max(0.05, z_min * 0.6), max(2.0, z_min * 1.2)
            auto_start = max(0.05, z_min * 0.88)
            auto_depth = max(0.5, (z_max - auto_start) * 1.18)
            return auto_start, auto_depth
        except Exception:
            return fallback_start, fallback_depth

    def render_overlay_depth_map(
        self,
        scene,
        mist_start: float,
        mist_depth: float,
        mist_falloff: str = 'LINEAR',
        max_dim: int = 320,
    ):
        """Fast <=320px camera Mist depth capture for the holographic GPU overlay in Eevee/photo mode."""
        orig_pct = scene.render.resolution_percentage
        try:
            base_max = max(int(scene.render.resolution_x), int(scene.render.resolution_y), 1)
            target_pct = max(5, min(100, int(round((float(max_dim) / float(base_max)) * 100.0))))
            scene.render.resolution_percentage = target_pct
            auto_start, auto_depth = self._compute_auto_mist_range(scene, mist_start, mist_depth)
            return self.render_depth_map_mist(scene, auto_start, auto_depth, mist_falloff)
        except Exception as exc:
            print(f"[NANO BANANA] Fast overlay depth capture skipped: {exc}")
            return None
        finally:
            scene.render.resolution_percentage = orig_pct
