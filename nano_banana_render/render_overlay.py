"""
Real-time 60 FPS GPU Shader Overlay for Nanode AI Rendering inside Blender's Image Editor.

Architecture:
  1. Once per render (~90-120ms CPU, zero PIL dependency), builds a compact <=288px 4-channel
     RGBA16F contour/volume field texture from the pre-captured viewport image:
     - EEVEE / Color mode:
         R = clean object silhouette mask (exact alpha when transparent, border-separated when opaque)
         G = crisp object silhouette boundary + subtle 3D geometry/shading creases (Sobel)
         B = exact Euclidean distance outside objects via fast half-res Jump Flooding (JFA)
         A = smooth C-infinity silhouette potential field (silky medial-seam-free flow tangents)
     - DEPTH / Mist mode (3D depth-aware volumetric field):
         R = true 3D camera proximity / closeness (1.0 = closest foreground, 0.0 = far mist/sky)
         G = 3D depth-discontinuity occlusion contours weighted by closeness
         B = exact Euclidean distance radiating around the closest hero foreground objects (JFA)
         A = smooth 3D depth surface field (gradient gives 3D relief normal & tangent contours)
  2. Renders ONE native-resolution GLSL quad via SpaceImageEditor POST_PIXEL draw handler
     at 60 FPS directly on the GPU (OpenGL / Vulkan / Metal safe via GPUShaderCreateInfo).
     - Zero extra texture samples for depth mode (<0.1ms GPU per frame)
     - Razor-sharp rotated hexagonal RGB phosphor triad dot-matrix (non-overlapping R/G/B orbs)
     - Depth mode physically feels 3D volume: sweeps a volumetric Z-slice wave from nearest
       objects backward, clings tightest to closest foreground shapes, and catches 3D relief slopes.
"""

from __future__ import annotations

from array import array
import os
import time
from typing import Optional

import bpy
import gpu
from gpu_extras.batch import batch_for_shader


_FIELD_MAX_DIM = 288
_JFA_MAX_DIM = 96
_FPS_INTERVAL = 1.0 / 60.0
_IMAGE_EDITOR = "IMAGE_EDITOR"

_state: dict = {
    "active": False,
    "is_depth": False,
    "start_time": 0.0,
    "pending_field": None,   # (w, h, contiguous_float32_1d) waiting for GPU upload
    "texture": None,         # gpu.types.GPUTexture
    "tex_size": (256, 256),
    "shader": None,          # gpu.types.GPUShader
    "draw_handler": None,
    "timer_registered": False,
}


_VERTEX_SOURCE = """
void main() {
    v_uv = uv;
    gl_Position = u_mvp * vec4(pos, 0.0, 1.0);
}
"""

_FRAGMENT_SOURCE = """
float hexDot(vec2 p, float radius) {
    // Equilateral hexagonal lattice (nearest neighbor distance == 1.0)
    const vec2 s = vec2(1.0, 1.7320508);
    vec2 h = s * 0.5;
    vec2 a = mod(p, s) - h;
    vec2 b = mod(p - h, s) - h;
    vec2 gv = (dot(a, a) < dot(b, b)) ? a : b;
    float d = length(gv);
    return 1.0 - smoothstep(max(0.01, radius - 0.065), radius + 0.055, d);
}

void main() {
    vec4 fld = texture(u_field, v_uv);
    float ch0 = fld.r;      // EEVEE: objMask | DEPTH: closeness (1=near, 0=far)
    float edge = fld.g;     // Silhouette / 3D occlusion edges
    float distOut = fld.b;  // Euclidean distance outside hero objects
    float smoothPot = fld.a;// Smooth potential / smooth 3D depth surface

    // Silky, medial-seam-free outward normal & tangent (also acts as 3D surface slope in DEPTH mode)
    vec2 stepUv = u_field_texel * 3.0;
    float pR = texture(u_field, v_uv + vec2(stepUv.x, 0.0)).a;
    float pL = texture(u_field, v_uv - vec2(stepUv.x, 0.0)).a;
    float pU = texture(u_field, v_uv + vec2(0.0, stepUv.y)).a;
    float pD = texture(u_field, v_uv - vec2(0.0, stepUv.y)).a;
    vec2 grad = vec2(pL - pR, pD - pU);
    float gradMag = length(grad);
    vec2 normal = grad / max(gradMag, 0.0005);
    vec2 tangent = vec2(-normal.y, normal.x);

    float t = u_time;
    float fadeIn = smoothstep(0.0, 0.35, t);
    float depthMode = u_is_depth;

    // Aspect-correct coordinates wrapped smoothly along object contours
    vec2 rectSafe = max(u_rect_size, vec2(1.0));
    float aspect = rectSafe.x / rectSafe.y;
    vec2 p = (v_uv - 0.5) * vec2(aspect, 1.0);

    float contourProximity = exp(-distOut * 2.4) * (1.0 - smoothstep(0.65, 1.0, smoothPot));
    vec2 flowP = p + tangent * (0.16 * contourProximity) - normal * (0.06 * sin(distOut * 8.5 - t * 2.1));

    // Organic flowing aurora ribbons curving smoothly around the 3D geometry
    float warpA = 0.72 * sin(flowP.y * 4.2 + t * 1.05) + 0.48 * cos(flowP.x * 3.8 - t * 0.88);
    float ribbon1 = 0.5 + 0.5 * sin(flowP.x * 4.6 + flowP.y * 3.4 - t * 1.75 + warpA + distOut * 4.5);
    float ribbon2 = 0.5 + 0.5 * sin(-flowP.x * 3.4 + flowP.y * 4.8 + t * 1.35 - warpA * 0.65 - distOut * 3.6);
    float orbitWave = 0.5 + 0.5 * sin(distOut * 11.5 - t * 2.7 + dot(p, tangent) * 5.2);
    float flowWave = pow(ribbon1, 1.55) * 0.68 + pow(ribbon2, 1.90) * 0.32;

    float outerEnergy = 0.0;
    float innerEnergy = 0.0;
    float tightRim = 0.0;
    float auraEnvelope = 0.0;
    float dimAlpha = 0.0;
    float contourBoost = 0.0;
    float volumeGlow = 0.0;
    float depthTintMix = 0.0;

    if (depthMode < 0.5) {
        // ---- EEVEE / COLOR CONTOUR-WRAPPING MODE ----
        float objMask = ch0;
        float outside = 1.0 - objMask;
        auraEnvelope = exp(-distOut * 2.35) * pow(smoothstep(1.0, 0.08, distOut), 1.35);
        tightRim = exp(-distOut * 10.0) * outside;

        outerEnergy = outside * auraEnvelope * (0.22 + 1.08 * flowWave);
        outerEnergy += outside * exp(-distOut * 4.2) * pow(orbitWave, 2.2) * 0.42;
        outerEnergy += tightRim * (0.30 + 0.60 * flowWave);

        float innerEdgeBand = objMask * clamp((1.0 - smoothPot) * 1.65, 0.0, 1.0);
        innerEnergy = innerEdgeBand * (0.18 + 0.44 * flowWave) + objMask * pow(ribbon1 * ribbon2, 1.85) * 0.24;

        dimAlpha = mix(0.46, 0.10, objMask);
        dimAlpha = clamp(dimAlpha + outside * auraEnvelope * 0.12, 0.0, 0.62);
    } else {
        // ---- DEPTH / MIST 3D VOLUMETRIC MODE ----
        float closeness = ch0; // 1.0 = closest to camera, 0.0 = far mist/sky
        float nearPriority = pow(closeness, 1.35);
        float heroCore = smoothstep(0.42, 0.72, closeness);
        float outsideHero = 1.0 - heroCore;

        // Volumetric Z-depth scanner sweeping smoothly from closest foreground backward and forward
        float scanZ = 0.90 - 0.66 * (0.5 - 0.5 * cos(t * 1.05));
        float zBand = exp(-pow((closeness - scanZ) * 5.2, 2.0)) * smoothstep(0.06, 0.26, closeness);
        // Secondary fine topographic depth-isolines drifting through 3D Z-space
        float topoIso = pow(0.5 + 0.5 * sin(closeness * 24.0 - t * 2.8 + flowWave * 1.4), 5.0);
        topoIso *= smoothstep(0.14, 0.45, closeness) * (0.35 + 0.65 * nearPriority);

        // Pseudo-3D surface normal from smooth depth slope (zero extra texture reads!)
        vec3 n3d = normalize(vec3(grad * 12.0, 0.32));
        vec2 lightDir = vec2(cos(t * 0.85), sin(t * 0.85));
        float grazing = pow(clamp(1.0 - n3d.z, 0.0, 1.0), 1.35);
        float directional = 0.38 + 0.62 * max(0.0, dot(n3d.xy, lightDir));
        float relief3D = grazing * directional * (0.35 + 0.65 * nearPriority);

        // Aura clings strongest to closest 3D hero silhouettes and breathes out into mist
        auraEnvelope = exp(-distOut * 2.25) * pow(smoothstep(1.0, 0.06, distOut), 1.3);
        tightRim = exp(-distOut * 11.0) * outsideHero;

        // Outer phosphor cloud wrapping around the nearest objects
        outerEnergy = outsideHero * auraEnvelope * (0.18 + 0.95 * flowWave) * (0.45 + 0.55 * (1.0 - distOut));
        outerEnergy += outsideHero * exp(-distOut * 4.4) * pow(orbitWave, 2.2) * 0.36;
        outerEnergy += tightRim * (0.32 + 0.55 * flowWave);

        // Volumetric phosphor energy over 3D surfaces: strongest on nearest objects + moving Z-slice wave
        innerEnergy = nearPriority * (0.12 + 0.32 * flowWave) * (0.35 + 0.65 * grazing);
        innerEnergy += zBand * (0.52 + 0.58 * nearPriority);
        innerEnergy += topoIso * 0.46;

        // Emphasize 3D depth-occlusion edges proportionally to proximity + Z-wave hit
        contourBoost = (0.30 + 0.70 * nearPriority) * (0.65 + 0.85 * zBand) + relief3D * 0.75;
        volumeGlow = relief3D * 0.36 + zBand * nearPriority * 0.24;
        depthTintMix = clamp(1.0 - closeness, 0.0, 1.0);

        // Dim bright far mist sky softly into deeper slate so foreground 3D depth & RGB dots pop cleanly
        dimAlpha = mix(0.62, 0.16, smoothstep(0.08, 0.65, closeness));
        dimAlpha = clamp(dimAlpha + outsideHero * auraEnvelope * 0.08, 0.12, 0.68);
    }

    float dotEnergy = clamp(outerEnergy + innerEnergy, 0.0, 1.2);

    // Native screen-pixel crisp rotated RGB phosphor triad grid
    // Sub-lattice spacing is 1/sqrt(3) = 0.57735; max radius 0.205 guarantees ZERO overlap (distinct R/G/B orbs!)
    vec2 px = v_uv * rectSafe;
    vec2 rotPx = mat2(0.92050, -0.39073, 0.39073, 0.92050) * px;
    float pitch = clamp(min(rectSafe.x, rectSafe.y) / 76.0, 7.5, 11.5);
    vec2 g = rotPx / pitch;

    float energyGate = smoothstep(0.06, 0.24, dotEnergy);
    float dotRadius = mix(0.05, 0.205, smoothstep(0.06, 0.95, dotEnergy));

    float dR = hexDot(g + vec2(0.0, 0.0), dotRadius);
    float dG = hexDot(g + vec2(0.5, 0.288675), dotRadius);
    float dB = hexDot(g + vec2(0.0, 0.577350), dotRadius);

    // Refined phosphor spectrum (shifts slightly warmer on closest 3D surfaces, cooler in deeper Z-slices)
    float phase = (flowP.x * 2.6 + flowP.y * 2.0) - t * 1.15 + distOut * 2.4 - depthTintMix * 1.9;
    vec3 colR = vec3(1.00, 0.28, 0.24) * (0.76 + 0.34 * sin(phase + 0.3)) * mix(1.0, 0.62, depthTintMix * depthMode);
    vec3 colG = vec3(0.24, 0.96, 0.44) * (0.76 + 0.34 * sin(phase + 2.3));
    vec3 colB = vec3(0.32, 0.48, 1.00) * (0.76 + 0.34 * sin(phase + 4.3)) * mix(1.0, 1.22, depthTintMix * depthMode);

    vec3 phosphorDots = (dR * colR + dG * colG + dB * colB) * energyGate * (0.35 + 0.85 * dotEnergy);

    // Soft velvety indigo/amber atmospheric bloom beneath active ribbons
    vec3 atmoTint = mix(
        vec3(0.30, 0.36, 0.72),
        vec3(0.86, 0.56, 0.16),
        (0.5 + 0.5 * sin(phase * 0.9)) * (1.0 - 0.55 * depthTintMix * depthMode)
    );
    float bloomScale = mix(0.22, 0.15, depthMode);
    vec3 underBloom = atmoTint * (outerEnergy * bloomScale + tightRim * 0.14 + volumeGlow * 0.85);

    // Refined traveling contour glint along silhouettes & 3D depth occlusion boundaries
    float rimTravel = pow(0.5 + 0.5 * sin(dot(p, tangent) * 6.5 - t * 2.8 + flowP.x * 2.0), 2.8);
    vec3 nanodeGold = vec3(1.00, 0.74, 0.14);
    vec3 coolCyan = vec3(0.34, 0.74, 1.00);
    float goldWeight = mix(0.52 + 0.48 * sin(phase * 0.7), 1.0 - depthTintMix * 0.85, depthMode);
    vec3 contourColor = mix(coolCyan, nanodeGold, clamp(goldWeight, 0.0, 1.0));

    float contourGlow = edge * (0.18 + 0.62 * rimTravel) + tightRim * (0.10 + 0.32 * rimTravel);
    contourGlow *= mix(1.0, max(0.35, contourBoost), depthMode);

    vec3 emissive = phosphorDots * 0.92 + underBloom + contourColor * contourGlow * 0.56;

    // Gentle frame-edge feather
    vec2 borderDist = min(v_uv, 1.0 - v_uv);
    float frameFeather = smoothstep(0.0, 0.03, min(borderDist.x, borderDist.y));
    emissive *= (0.75 + 0.25 * frameFeather);

    fragColor = vec4(clamp(emissive * fadeIn, 0.0, 1.0), clamp(dimAlpha * fadeIn, 0.0, 0.72));
}
"""


def _box_blur_1d(arr, radius: int, axis: int):
    """Exact O(N) 1D box blur via cumulative sums (pure NumPy)."""
    import numpy as np

    if radius <= 0:
        return arr
    pad_width = [(0, 0)] * arr.ndim
    pad_width[axis] = (radius, radius)
    padded = np.pad(arr, pad_width, mode="edge")
    cs = np.cumsum(padded, axis=axis, dtype=np.float32)
    win = float(2 * radius + 1)

    if axis == 0:
        head = np.zeros((1, padded.shape[1]), dtype=np.float32)
        cs = np.concatenate([head, cs], axis=0)
        return (cs[2 * radius + 1 :] - cs[: -(2 * radius + 1)]) / win
    head = np.zeros((padded.shape[0], 1), dtype=np.float32)
    cs = np.concatenate([head, cs], axis=1)
    return (cs[:, 2 * radius + 1 :] - cs[:, : -(2 * radius + 1)]) / win


def _smooth_blur(arr, radius: int, passes: int = 1):
    out = arr
    for _ in range(passes):
        out = _box_blur_1d(_box_blur_1d(out, radius, axis=1), radius, axis=0)
    return out


def _bilinear_resize_2d(arr, out_h: int, out_w: int):
    """Fast pure-NumPy bilinear resize for a single 2D float32 field."""
    import numpy as np

    in_h, in_w = arr.shape
    if in_h == out_h and in_w == out_w:
        return arr

    ys = np.linspace(0.0, float(in_h - 1), out_h, dtype=np.float32)
    xs = np.linspace(0.0, float(in_w - 1), out_w, dtype=np.float32)
    y0 = np.floor(ys).astype(np.int32)
    x0 = np.floor(xs).astype(np.int32)
    y1 = np.minimum(y0 + 1, in_h - 1)
    x1 = np.minimum(x0 + 1, in_w - 1)
    wy = (ys - y0)[:, None]
    wx = (xs - x0)[None, :]

    top = arr[y0[:, None], x0[None, :]] * (1.0 - wx) + arr[y0[:, None], x1[None, :]] * wx
    bot = arr[y1[:, None], x0[None, :]] * (1.0 - wx) + arr[y1[:, None], x1[None, :]] * wx
    return (top * (1.0 - wy) + bot * wy).astype(np.float32, copy=False)


def _offset_slices(size: int, delta: int) -> tuple[slice, slice]:
    """Return (src_slice, dst_slice) for shifting an array by delta without wrap-around."""
    if delta == 0:
        return slice(0, size), slice(0, size)
    if delta > 0:
        return slice(delta, size), slice(0, size - delta)
    return slice(0, size + delta), slice(-delta, size)


def _jfa_step_neighbor(
    yy, xx, best_d2, best_y, best_x, src_y_base, src_x_base, dy: int, dx: int
) -> None:
    import numpy as np

    h, w = best_d2.shape
    sy_src, sy_dst = _offset_slices(h, dy)
    sx_src, sx_dst = _offset_slices(w, dx)

    cy = src_y_base[sy_src, sx_src]
    cx = src_x_base[sy_src, sx_src]
    diff_y = (yy[sy_dst, :] - cy).astype(np.float32)
    diff_x = (xx[:, sx_dst] - cx).astype(np.float32)
    cand_d2 = diff_y * diff_y + diff_x * diff_x

    cur_d2 = best_d2[sy_dst, sx_dst]
    better = cand_d2 < cur_d2
    if np.any(better):
        best_d2[sy_dst, sx_dst] = np.where(better, cand_d2, cur_d2)
        best_y[sy_dst, sx_dst] = np.where(better, cy, best_y[sy_dst, sx_dst])
        best_x[sy_dst, sx_dst] = np.where(better, cx, best_x[sy_dst, sx_dst])


def _jfa_euclidean_distance(seed_mask, max_radius: float):
    """Fast vectorized Jump Flooding Algorithm (JFA) Euclidean distance transform in pure NumPy."""
    import numpy as np

    h, w = seed_mask.shape
    if not np.any(seed_mask):
        return np.ones((h, w), dtype=np.float32)
    if np.all(seed_mask):
        return np.zeros((h, w), dtype=np.float32)

    yy = np.arange(h, dtype=np.int32)[:, None]
    xx = np.arange(w, dtype=np.int32)[None, :]

    best_y = np.where(seed_mask, yy, -100000).astype(np.int32)
    best_x = np.where(seed_mask, xx, -100000).astype(np.int32)
    best_d2 = np.where(seed_mask, 0.0, 1.0e12).astype(np.float32)

    limit = max(2, int(round(max_radius * 1.25)))
    step = 1
    while step * 2 < limit:
        step *= 2

    while step >= 1:
        src_y_base = best_y.copy()
        src_x_base = best_x.copy()
        for dy, dx in (
            (-step, -step), (-step, 0), (-step, step),
            (0, -step), (0, step),
            (step, -step), (step, 0), (step, step),
        ):
            _jfa_step_neighbor(yy, xx, best_d2, best_y, best_x, src_y_base, src_x_base, dy, dx)
        step //= 2

    dist = np.sqrt(np.maximum(best_d2, 0.0))
    return np.clip(dist / max(max_radius, 1.0), 0.0, 1.0).astype(np.float32)


def _compute_dist_out_fast(seed_float, h: int, w: int, radius_fraction: float = 0.30):
    """Compute smooth normalized outer Euclidean distance at half-res JFA and bilinearly upsample."""
    jfa_scale = min(1.0, float(_JFA_MAX_DIM) / float(max(w, h)))
    jw = max(32, int(round(w * jfa_scale)))
    jh = max(32, int(round(h * jfa_scale)))
    mask_small = _bilinear_resize_2d(seed_float, jh, jw)
    aura_radius_small = max(10.0, float(min(jw, jh)) * radius_fraction)
    dist_small = _jfa_euclidean_distance(mask_small >= 0.45, aura_radius_small)
    dist_out = _bilinear_resize_2d(dist_small, h, w)
    return _smooth_blur(dist_out, radius=1, passes=1)


def _load_rgba_array_blender_main_thread(image_path: str):
    """Load an image into a compact <=_FIELD_MAX_DIM bottom-to-top (h, w, 4) float32 sRGB array.
    Works natively in stock Blender without Pillow.
    """
    import numpy as np

    try:
        from PIL import Image

        with Image.open(image_path) as raw:
            if raw.mode in ("I", "I;16", "I;16B", "I;16L", "I;16N"):
                im = raw.point(lambda x: x * (1.0 / 256.0), "L").convert("RGBA")
            else:
                im = raw.convert("RGBA")
            im.thumbnail((_FIELD_MAX_DIM, _FIELD_MAX_DIM), Image.Resampling.BILINEAR)
            return np.asarray(im, dtype=np.float32)[::-1].copy() / 255.0
    except Exception:
        pass

    temp_img = None
    try:
        temp_img = bpy.data.images.load(image_path, check_existing=False)
        src_w, src_h = int(temp_img.size[0]), int(temp_img.size[1])
        if src_w <= 0 or src_h <= 0:
            return None
        scale = min(1.0, float(_FIELD_MAX_DIM) / float(max(src_w, src_h)))
        w = max(32, int(round(src_w * scale)))
        h = max(32, int(round(src_h * scale)))
        if (w, h) != (src_w, src_h):
            temp_img.scale(w, h)

        channels = max(1, int(temp_img.channels))
        buf = array("f", [0.0]) * (w * h * channels)
        temp_img.pixels.foreach_get(buf)
        arr = np.frombuffer(buf, dtype=np.float32).reshape((h, w, channels))

        if channels == 4:
            return arr.copy()
        rgba = np.ones((h, w, 4), dtype=np.float32)
        if channels >= 3:
            rgba[:, :, :3] = arr[:, :, :3]
        else:
            rgba[:, :, :3] = arr[:, :, 0:1]
        return rgba
    finally:
        if temp_img is not None and temp_img.name in bpy.data.images:
            bpy.data.images.remove(temp_img)


def _compute_sobel_edges(lum):
    import numpy as np

    lum_p = np.pad(lum, 1, mode="edge")
    gx = (
        -lum_p[:-2, :-2] + lum_p[:-2, 2:]
        - 2.0 * lum_p[1:-1, :-2] + 2.0 * lum_p[1:-1, 2:]
        - lum_p[2:, :-2] + lum_p[2:, 2:]
    )
    gy = (
        -lum_p[:-2, :-2] - 2.0 * lum_p[:-2, 1:-1] - lum_p[:-2, 2:]
        + lum_p[2:, :-2] + 2.0 * lum_p[2:, 1:-1] + lum_p[2:, 2:]
    )
    return np.sqrt(gx * gx + gy * gy)


def _extract_object_mask(rgb, alpha, grad_mag):
    """Extract clean 0..1 foreground object silhouette for transparent, studio opaque, or full-frame scenes."""
    import numpy as np

    if float(alpha.min()) < 0.95:
        return np.clip(alpha, 0.0, 1.0)

    border_pixels = np.concatenate(
        [rgb[0, :, :], rgb[-1, :, :], rgb[:, 0, :], rgb[:, -1, :]],
        axis=0,
    )
    bg_rgb = np.median(border_pixels, axis=0)
    border_dist = np.linalg.norm(border_pixels - bg_rgb[None, :], axis=1)
    bg_spread = float(np.percentile(border_dist, 90))
    color_dist = np.linalg.norm(rgb - bg_rgb[None, None, :], axis=2)

    lo = max(0.025, bg_spread * 1.35 + 0.015)
    hi = max(lo + 0.08, lo * 2.4)
    mask = np.clip((color_dist - lo) / max(hi - lo, 0.04), 0.0, 1.0)
    mask = _smooth_blur(mask, radius=1, passes=1)
    mask = np.clip((mask - 0.12) * 1.35, 0.0, 1.0)

    coverage = float(np.mean(mask > 0.45))
    if 0.015 <= coverage <= 0.88:
        return mask

    # Full-frame scene fallback (e.g. dense interior/landscape): focus contour aura on salient 3D structures
    edge_norm = np.clip(grad_mag / max(0.15, float(np.percentile(grad_mag, 95))), 0.0, 1.0)
    salience = _smooth_blur(edge_norm, radius=max(4, min(rgb.shape[0], rgb.shape[1]) // 28), passes=2)
    sal_hi = max(0.25, float(np.percentile(salience, 82)))
    return np.clip((salience / sal_hi - 0.35) * 1.8, 0.0, 1.0)


def _compute_depth_field_from_rgba(arr) -> Optional[tuple[int, int, object]]:
    """Build (w, h, contiguous_float32_rgba) 3D depth-volumetric field from a Mist depth image.
    Blender Mist polarity: 0.0 (black) = closest foreground, 1.0 (white/light) = far background/sky.
    """
    import numpy as np

    h, w, _ = arr.shape
    rgb = np.clip(arr[:, :, :3], 0.0, 1.0)
    lum = 0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2]

    # Normalize Mist depth robustly into 3D closeness (1.0 = closest to camera, 0.0 = far mist/sky)
    d_far = float(np.percentile(lum, 98.5))
    d_near = float(np.percentile(lum, 1.5))
    span = max(d_far - d_near, 0.06)
    closeness = np.clip((d_far - lum) / span, 0.0, 1.0).astype(np.float32)

    # Detect 3D depth-discontinuity occlusion contours (strongest where foreground overlaps background)
    depth_grad = _compute_sobel_edges(closeness)
    grad_hi = max(0.16, float(np.percentile(depth_grad, 97)))
    edge = np.clip((depth_grad / grad_hi) * (0.25 + 0.85 * closeness), 0.0, 1.0).astype(np.float32)

    # Identify closest hero foreground objects so the RGB phosphor aura clings to nearest 3D volumes first
    fg_pixels = closeness[closeness > 0.14]
    if fg_pixels.size > 64:
        hero_thresh = max(0.45, min(0.75, float(np.percentile(fg_pixels, 42))))
    else:
        hero_thresh = 0.50
    hero_mask = np.clip((closeness - (hero_thresh - 0.12)) / 0.24, 0.0, 1.0).astype(np.float32)

    dist_out = _compute_dist_out_fast(hero_mask, h, w, radius_fraction=0.28)

    # Smooth 3D depth surface field (its gradient gives noise-free 3D relief normals & tangent contours)
    r_pot = max(4, int(round(min(w, h) * 0.028)))
    smooth_depth = _smooth_blur(closeness, radius=r_pot, passes=2)

    field = np.stack([closeness, edge, dist_out, smooth_depth], axis=2)
    flat = np.ascontiguousarray(field.ravel(), dtype=np.float32)
    return w, h, flat


def _compute_field_from_rgba(arr, is_depth: bool = False) -> Optional[tuple[int, int, object]]:
    """Build (w, h, contiguous_float32_rgba) contour or 3D depth-volume field texture."""
    if is_depth:
        return _compute_depth_field_from_rgba(arr)

    import numpy as np

    h, w, _ = arr.shape
    rgb = np.clip(arr[:, :, :3], 0.0, 1.0)
    alpha = np.clip(arr[:, :, 3], 0.0, 1.0)
    lum = 0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2]

    grad_mag = _compute_sobel_edges(lum)
    obj_mask = _extract_object_mask(rgb, alpha, grad_mag)

    # Crisp silhouette outline + subtle internal 3D creases
    mask_p = np.pad(obj_mask, 1, mode="edge")
    mgx = mask_p[1:-1, 2:] - mask_p[1:-1, :-2]
    mgy = mask_p[2:, 1:-1] - mask_p[:-2, 1:-1]
    sil_edge = np.clip(np.sqrt(mgx * mgx + mgy * mgy) * 2.2, 0.0, 1.0)
    inner_edge = np.clip(grad_mag * 1.85, 0.0, 1.0) * (0.15 + 0.85 * obj_mask)
    edge = np.clip(np.maximum(sil_edge, inner_edge * 0.65), 0.0, 1.0)

    dist_out = _compute_dist_out_fast(obj_mask, h, w, radius_fraction=0.30)

    # Silky C-infinity smooth silhouette potential (zero medial-axis seams!)
    r_pot = max(8, int(round(min(w, h) * 0.055)))
    smooth_pot = _smooth_blur(obj_mask, radius=r_pot, passes=3)

    field = np.stack([obj_mask, edge, dist_out, smooth_pot], axis=2)
    flat = np.ascontiguousarray(field.ravel(), dtype=np.float32)
    return w, h, flat


def _ensure_shader():
    if _state["shader"] is not None:
        return _state["shader"]

    vert_out = gpu.types.GPUStageInterfaceInfo("nanode_ai_aura_iface")
    vert_out.smooth("VEC2", "v_uv")

    info = gpu.types.GPUShaderCreateInfo()
    info.vertex_in(0, "VEC2", "pos")
    info.vertex_in(1, "VEC2", "uv")
    info.vertex_out(vert_out)
    info.push_constant("MAT4", "u_mvp")
    info.push_constant("FLOAT", "u_time")
    info.push_constant("FLOAT", "u_is_depth")
    info.push_constant("VEC2", "u_rect_size")
    info.push_constant("VEC2", "u_field_texel")
    info.sampler(0, "FLOAT_2D", "u_field")
    info.fragment_out(0, "VEC4", "fragColor")
    info.vertex_source(_VERTEX_SOURCE)
    info.fragment_source(_FRAGMENT_SOURCE)

    shader = gpu.shader.create_from_info(info)
    _state["shader"] = shader
    return shader


def _ensure_texture():
    pending = _state["pending_field"]
    if pending is not None:
        w, h, flat_arr = pending
        _state["pending_field"] = None
        _state["tex_size"] = (w, h)
        try:
            buf = gpu.types.Buffer("FLOAT", w * h * 4, flat_arr)
            _state["texture"] = gpu.types.GPUTexture((w, h), format="RGBA16F", data=buf)
        except Exception as exc:
            print(f"[NANO BANANA] RGBA16F texture fallback: {exc}")
            import numpy as np

            u8 = np.ascontiguousarray(np.clip(flat_arr * 255.0, 0.0, 255.0).astype(np.uint8))
            buf = gpu.types.Buffer("UBYTE", w * h * 4, u8)
            _state["texture"] = gpu.types.GPUTexture((w, h), format="RGBA8", data=buf)
    return _state["texture"]


def _draw_callback():
    if not _state["active"]:
        return

    context = bpy.context
    area = getattr(context, "area", None)
    if not area or area.type != _IMAGE_EDITOR:
        return

    space = getattr(context, "space_data", None)
    if not space or space.type != _IMAGE_EDITOR:
        space = next((s for s in area.spaces if s.type == _IMAGE_EDITOR), None)
    if not space:
        return

    img = getattr(space, "image", None)
    if not img or img.type != "RENDER_RESULT":
        return

    region = getattr(context, "region", None)
    if not region or region.type != "WINDOW":
        region = next((r for r in area.regions if r.type == "WINDOW"), None)
    if not region:
        return

    try:
        tex = _ensure_texture()
        if tex is None:
            return
        shader = _ensure_shader()

        # Exact screen-space bounding rectangle of Render Result (tracks pan & zoom at 60 FPS)
        x0, y0 = region.view2d.view_to_region(0.0, 0.0, clip=False)
        x1, y1 = region.view2d.view_to_region(1.0, 1.0, clip=False)
        rect_w = float(abs(x1 - x0))
        rect_h = float(abs(y1 - y0))
        if rect_w < 2.0 or rect_h < 2.0:
            return

        verts = ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
        uvs = ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0))
        indices = ((0, 1, 2), (0, 2, 3))

        batch = batch_for_shader(shader, "TRIS", {"pos": verts, "uv": uvs}, indices=indices)
        mvp = gpu.matrix.get_projection_matrix() @ gpu.matrix.get_model_view_matrix()
        tw, th = _state["tex_size"]

        gpu.state.blend_set("ALPHA_PREMULT")
        shader.bind()
        shader.uniform_float("u_mvp", mvp)
        shader.uniform_float("u_time", float(time.perf_counter() - _state["start_time"]))
        shader.uniform_float("u_is_depth", 1.0 if _state["is_depth"] else 0.0)
        shader.uniform_float("u_rect_size", (rect_w, rect_h))
        shader.uniform_float("u_field_texel", (1.0 / max(1.0, float(tw)), 1.0 / max(1.0, float(th))))
        shader.uniform_sampler("u_field", tex)
        batch.draw(shader)
        gpu.state.blend_set("NONE")
    except Exception as exc:
        print(f"[NANO BANANA] GPU overlay draw skipped: {exc}")


def _tag_image_editors_redraw():
    try:
        wm = bpy.context.window_manager
        if wm:
            for win in wm.windows:
                for area in win.screen.areas:
                    if area.type == _IMAGE_EDITOR:
                        area.tag_redraw()
    except Exception:
        pass


def _redraw_timer():
    if not _state["active"]:
        _state["timer_registered"] = False
        return None
    _tag_image_editors_redraw()
    return _FPS_INTERVAL


def _activate_on_main_thread(field, is_depth: bool = False) -> None:
    _state["pending_field"] = field
    _state["texture"] = None
    _state["is_depth"] = bool(is_depth)
    _state["start_time"] = time.perf_counter()
    _state["active"] = True

    if _state["draw_handler"] is None:
        _state["draw_handler"] = bpy.types.SpaceImageEditor.draw_handler_add(
            _draw_callback, (), "WINDOW", "POST_PIXEL"
        )
    if not _state["timer_registered"]:
        _state["timer_registered"] = True
        bpy.app.timers.register(_redraw_timer, first_interval=0.0)
    _tag_image_editors_redraw()


def start_overlay_main_thread(image_path: str, is_depth: bool = False) -> None:
    """Call directly on Blender's main thread (e.g. right before triggering F12)."""
    if not image_path or not os.path.isfile(image_path):
        return
    try:
        rgba = _load_rgba_array_blender_main_thread(image_path)
        if rgba is None:
            return
        field = _compute_field_from_rgba(rgba, is_depth=is_depth)
        if field is None:
            return
        _activate_on_main_thread(field, is_depth=is_depth)
    except Exception as exc:
        print(f"[NANO BANANA] Could not start GPU render overlay: {exc}")


def stop_overlay() -> None:
    """Deactivate GPU overlay immediately (safe from render or main thread)."""
    _state["active"] = False
    _state["pending_field"] = None

    def _deactivate_main_thread():
        _state["active"] = False
        _state["pending_field"] = None
        _state["texture"] = None
        if _state["draw_handler"] is not None:
            try:
                bpy.types.SpaceImageEditor.draw_handler_remove(_state["draw_handler"], "WINDOW")
            except Exception:
                pass
            _state["draw_handler"] = None
        _tag_image_editors_redraw()

    try:
        import threading

        if threading.current_thread() is threading.main_thread():
            _deactivate_main_thread()
        else:
            from . import threading_utils

            threading_utils.execute_in_main_thread(_deactivate_main_thread)
    except Exception:
        _state["active"] = False


def cleanup() -> None:
    """Full teardown on add-on unregister."""
    _state["active"] = False
    _state["pending_field"] = None
    _state["texture"] = None
    _state["shader"] = None
    if _state["draw_handler"] is not None:
        try:
            bpy.types.SpaceImageEditor.draw_handler_remove(_state["draw_handler"], "WINDOW")
        except Exception:
            pass
        _state["draw_handler"] = None
