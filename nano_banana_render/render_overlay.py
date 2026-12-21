"""
Real-time 60 FPS Holographic Halftone + Chromatic Dispersion GPU Overlay
for Nanode AI Rendering & Image Editor Editing.

Optimized Architecture:
  1. Offline / On-Demand Depth & Wide-Normal Pre-Pass (runs ONCE per image or slider change):
     - Uses true 3D camera Mist depth map (never raw photo luminance for volume).
     - Edge-preserving Guided/Bilateral blur (`depthBlurRadius`) + foreground contrast curve
       (`foregroundBias`) + wide-kernel 3x3 Scharr 3D normals (`offset 4..10 texels`, `normalStrength`).
     - Packs everything into ONE `RGBA16F` GPU texture (`u_volume_map`, <= 320px, linear filtering):
         R = normal.x (-1..+1), G = normal.y (-1..+1), B = smoothDepth (0..1), A = softEdgeMask (0..1)
  2. Single-Sample Real-Time Fragment Shader (60 FPS, zero CPU particle simulation):
     - Strictly ONE `texture(u_volume_map, v_uv)` lookup per pixel.
     - Dots materialize organically as the first wave sweeps in (never snapping into a rigid grid),
       stay gently alive with per-cell organic shimmer while flowing AROUND 3D objects, and get
       physically swept/carried away by the soft feathered reveal wave without ever freezing.
     - Reveal blends `u_before` -> `u_after` (pre-decoded off the main thread!) directly on the GPU
       across a wide silky feather with the exact same prismatic halftone palette, then hands off
       seamlessly to Blender's native full-res image at progress == 1.0.
  3. Zero Per-Frame Allocations & Region-Only Redraws:
     - `GPUShader` and unit-quad `GPUBatch` cached once; only the matching `IMAGE_EDITOR` WINDOW
       region is tagged for redraw (skipping headers, toolbars, N-panels, and 3D viewports).
"""

from __future__ import annotations

from array import array
import io
import os
import time
from typing import Callable, Optional

import bpy
import gpu
from gpu_extras.batch import batch_for_shader


_FIELD_MAX_DIM = 320
_BEFORE_MAX_DIM = 1280
_FPS_INTERVAL = 1.0 / 60.0
_REVEAL_DURATION = 1.10
_HOLD_TIMEOUT_SECONDS = 6.0
_IMAGE_EDITOR = "IMAGE_EDITOR"

_DEFAULT_PARAMS = {
    "debug_view": 0,          # 0=Final, 1=Smoothed Depth, 2=Normals, 3=Effect Only
    "depth_blur_radius": 6.0,
    "normal_strength": 2.4,
    "depth_warp": 0.75,
    "foreground_bias": 0.18,
    "dot_scale": 4.2,
    "dispersion": 0.65,
    "effect_opacity": 0.85,
}

_DEBUG_VIEW_MAP = {
    "FINAL": 0,
    "SMOOTH_DEPTH": 1,
    "NORMALS": 2,
    "EFFECT_ONLY": 3,
}

_state: dict = {
    "active": False,
    "is_depth": False,
    "match_render_result": True,
    "target_image_names": set(),
    "start_time": 0.0,
    "reveal_mode": 0,          # 0 = waiting hologram, 1 = waiting while finalizing (keeps moving!), 2 = smooth reveal
    "hold_start_time": 0.0,
    "reveal_start_time": 0.0,
    "reveal_armed": False,     # absorbs first-frame texture upload before reveal starts moving
    "reveal_progress": 0.0,    # dt-clamped silky 0..1 progress
    "last_reveal_draw_time": 0.0,
    "on_reveal_done": None,    # deferred callback (e.g. history save) executed AFTER reveal completes
    "raw_depth_2d": None,      # cached (h, w) float32 closeness in [0, 1]
    "cached_depth_aspect": 0.0,
    "prepass_key": None,       # (round(blur, 2), round(fg_bias, 3), round(normal_strength, 2))
    "pending_volume": None,    # (w, h, contiguous_float32_1d)
    "pending_before": None,    # (w, h, contiguous_float32_1d)
    "pending_after": None,     # (w, h, contiguous_float32_1d) decoded on worker thread!
    "volume_texture": None,    # gpu.types.GPUTexture (RGBA16F u_volume_map)
    "before_texture": None,    # gpu.types.GPUTexture (RGBA8 u_before)
    "after_texture": None,     # gpu.types.GPUTexture (RGBA8 u_after)
    "has_after_texture": False,
    "shader": None,            # cached gpu.types.GPUShader
    "quad_batch": None,        # cached unit-quad GPUBatch
    "draw_handler": None,
    "timer_registered": False,
}


_VERTEX_SOURCE = """
void main() {
    v_uv = uv;
    vec2 screenPos = u_rect_origin + pos * u_rect_size;
    gl_Position = u_mvp * vec4(screenPos, 0.0, 1.0);
}
"""

_FRAGMENT_SOURCE = """
float hash21(vec2 p) {
    p = fract(p * vec2(127.1, 311.7));
    p += dot(p, p + 34.23);
    return fract(p.x * p.y);
}

float vnoise(vec2 p) {
    vec2 i = floor(p);
    vec2 f = fract(p);
    vec2 u = f * f * (3.0 - 2.0 * f);
    return mix(
        mix(hash21(i), hash21(i + vec2(1.0, 0.0)), u.x),
        mix(hash21(i + vec2(0.0, 1.0)), hash21(i + vec2(1.0, 1.0)), u.x),
        u.y
    );
}

float fbm3(vec2 p) {
    float v = 0.0;
    float a = 0.54;
    const mat2 rot = mat2(0.80, -0.60, 0.60, 0.80);
    for (int i = 0; i < 3; i++) {
        v += a * vnoise(p);
        p = rot * p * 2.02 + vec2(1.7, 9.2);
        a *= 0.48;
    }
    return v;
}

// Crisp, ultra-fine micro-lens halftone dot matrix (rotated 28 deg, zero chunky moire)
float microLensDot(vec2 px, float pitch, float intensity) {
    const mat2 rot = mat2(0.882948, -0.469472, 0.469472, 0.882948);
    float safePitch = max(pitch, 2.5);
    vec2 g = (rot * px) / safePitch;
    vec2 cell = fract(g) - 0.5;
    float d = length(cell);

    float r = mix(0.02, 0.34, smoothstep(0.03, 0.92, intensity));
    float aa = clamp(0.85 / safePitch, 0.11, 0.24);
    float dotShape = 1.0 - smoothstep(max(0.0, r - aa), r + aa, d);
    return dotShape * smoothstep(0.02, 0.22, intensity);
}

// WAITING EFFECT: Silky domain-warped 3D aurora turbulence flowing AROUND objects & catching silhouettes
// Zero sharp noise edges, strictly uses the single pre-baked volumeMap sample!
float evalWaitingTurbulenceChannel(
    vec2 p,
    float smoothDepth,
    float edgeMask,
    vec3 N,
    vec2 q,
    float turb,
    float t,
    float chOffset,
    float warpMul
) {
    vec2 windDir = normalize(vec2(0.92, 0.38));
    vec2 tangent = vec2(-N.y, N.x);

    // Foreground core mask: turbulence flows around objects & hugs silhouettes without flooding interiors
    float fgStart = clamp(u_foreground_bias, 0.02, 0.78);
    float fgCore = smoothstep(fgStart, min(1.0, fgStart + 0.42), smoothDepth);
    float aroundMask = 1.0 - fgCore * 0.88;

    // Smooth aerodynamic streamline bending around 3D obstacles via pre-baked wide normals
    float slope = clamp(1.0 - N.z, 0.0, 1.0);
    float deflect = (0.25 + 0.75 * max(edgeMask, slope)) * (u_depth_warp * warpMul);
    float tanFlow = dot(windDir, tangent);
    vec2 flowP = p
               + tangent * (tanFlow * 0.28 * deflect)
               + N.xy * (0.14 * deflect)
               - windDir * (0.16 * smoothDepth * u_depth_warp * warpMul);

    // Silky curved billowing aurora curtains (soft Gaussian ribbons, zero hard noise edges!)
    float phase1 = dot(flowP, vec2(2.05, -1.35)) - t * (0.95 + chOffset * 0.45)
                 + (turb - 0.5) * 3.4 + (q.x - 0.5) * 1.8
                 - smoothDepth * (u_depth_warp * 1.45 * warpMul)
                 + chOffset * 2.4;
    float phase2 = dot(flowP, vec2(1.55, 1.45)) - t * (0.68 - chOffset * 0.30)
                 - (turb - 0.5) * 2.6 + (q.y - 0.5) * 1.9
                 + smoothDepth * (u_depth_warp * 0.75 * warpMul)
                 - chOffset * 1.8;

    float curtain1 = exp(-pow(sin(phase1) * 1.72, 2.0));
    float curtain2 = exp(-pow(sin(phase2) * 1.95, 2.0)) * 0.62;
    // Soft large-scale pocket mask so empty space breathes naturally (no flat full-screen dot fill!)
    float pocket = smoothstep(0.28, 0.78, turb * 0.72 + q.x * 0.28);
    float aurora = clamp((curtain1 * 0.90 + curtain2 * 0.55) * (0.35 + 0.65 * pocket), 0.0, 1.18);

    // Layer A: Flowing turbulence in surrounding air
    float surroundFlow = aurora * aroundMask;

    // Layer B: Luminous silhouette & 3D contour catch where turbulence wraps around object edges
    float fresnel = pow(slope, 1.45);
    float silhouette = clamp(edgeMask * 0.90 + fresnel * 0.80, 0.0, 1.0);
    float boundaryWeight = 1.0 - smoothstep(0.68, 0.96, fgCore) * 0.65;
    float rimCatch = silhouette * (0.28 + 0.88 * aurora) * boundaryWeight * 0.92;

    return clamp(surroundFlow + rimCatch, 0.0, 1.25);
}

// FINAL REVEAL WAVE ONLY: Single localized silky wave sweeping top -> bottom once to unveil AI result
float evalRevealWaveChannel(
    vec2 uv,
    float smoothDepth,
    float edgeMask,
    vec3 N,
    float turb,
    float sweepY,
    float t,
    float chOffset,
    float warpMul,
    float bandWidth
) {
    float fgStart = clamp(u_foreground_bias, 0.02, 0.78);
    float fgCore = smoothstep(fgStart, min(1.0, fgStart + 0.42), smoothDepth);

    float arch = 0.055 * sin(uv.x * 3.15 + t * 0.70 + chOffset * 5.0)
               + 0.032 * (turb - 0.5)
               - smoothDepth * (u_depth_warp * 0.22 * warpMul)
               + N.y * (u_depth_warp * 0.10 * warpMul);

    float dy = uv.y - (sweepY + arch + chOffset);
    float coreRibbon = exp(-pow(dy / bandWidth, 2.0));
    float trailMask = smoothstep(-0.02, 0.05, dy);
    float softTrail = exp(-pow(max(dy, 0.0) / (bandWidth * 1.95), 2.0)) * 0.44 * trailMask;
    float ribbon = clamp(coreRibbon + softTrail, 0.0, 1.18);

    float fresnel = pow(clamp(1.0 - N.z, 0.0, 1.0), 1.50);
    float rimBoost = clamp(edgeMask * 0.80 + fresnel * 0.70, 0.0, 1.0) * (1.0 - smoothstep(0.68, 0.96, fgCore) * 0.55);
    return clamp(ribbon * (0.85 + 0.35 * turb) + rimBoost * coreRibbon * 0.45, 0.0, 1.28);
}

// Highlight-safe Screen / Soft Additive blend over the original photo (preserves white highlights)
vec3 blendScreenHighlightSafe(vec3 baseRgb, vec3 fxRgb, float opacity) {
    float baseLum = dot(baseRgb, vec3(0.2126, 0.7152, 0.0722));
    float highlightGuard = 1.0 - smoothstep(0.62, 0.98, baseLum) * 0.62;
    vec3 safeFx = clamp(fxRgb * opacity * highlightGuard, 0.0, 1.0);
    vec3 screened = 1.0 - (1.0 - baseRgb) * (1.0 - safeFx);
    vec3 softAdd = baseRgb + safeFx * (0.42 * (1.0 - baseRgb));
    return clamp(mix(screened, softAdd, 0.22), 0.0, 1.0);
}

void main() {
    // STRICTLY ONE sample from pre-baked RGBA16F volumeMap per pixel:
    //   R = normal.x (-1..1), G = normal.y (-1..1), B = smoothDepth (0..1), A = edgeMask (0..1)
    vec4 vol = texture(u_volume_map, v_uv);
    vec2 nxy = clamp(vol.rg, vec2(-0.98), vec2(0.98));
    float nz = sqrt(max(0.02, 1.0 - dot(nxy, nxy)));
    vec3 N = normalize(vec3(nxy, nz));
    float smoothDepth = clamp(vol.b, 0.0, 1.0);
    float edgeMask = clamp(vol.a, 0.0, 1.0);

    // ---- DEBUG VIEW 1: Smoothed Depth ----
    if (u_debug_view > 0.5 && u_debug_view < 1.5) {
        vec3 depthVis = vec3(smoothDepth) + vec3(0.32, 0.22, 0.04) * edgeMask;
        fragColor = vec4(clamp(depthVis, 0.0, 1.0), 1.0);
        return;
    }
    // ---- DEBUG VIEW 2: Wide-Kernel 3D Normals ----
    if (u_debug_view >= 1.5 && u_debug_view < 2.5) {
        fragColor = vec4(clamp(N * 0.5 + 0.5, 0.0, 1.0), 1.0);
        return;
    }

    float t = u_time;
    vec2 rectSafe = max(abs(u_rect_size), vec2(1.0));
    float aspect = rectSafe.x / rectSafe.y;
    vec2 p = vec2(v_uv.x * aspect, v_uv.y);
    vec2 px = v_uv * rectSafe;
    float spread = clamp(u_dispersion, 0.0, 2.0);
    float fadeIn = smoothstep(0.0, 0.40, t);

    // Shared 2-stage smooth domain-warped fluid turbulence (computed once, drives all 3 RGB channels!)
    vec2 windDir = normalize(vec2(0.92, 0.38));
    vec2 drift1 = windDir * (t * 0.42);
    vec2 drift2 = vec2(windDir.x * 1.25, -windDir.y * 0.55) * (t * 0.36);
    vec2 q = vec2(
        fbm3(p * 1.65 - drift1 + vec2(0.0, 1.3)),
        fbm3(p * 1.65 - drift1 + vec2(4.7, 2.6))
    );
    float turb = fbm3(p * 1.85 + (q - 0.5) * 2.15 - drift2);

    // Subtle 3D normal warp on micro-lens coordinates so dots curve organically over 3D silhouettes
    vec2 lensPx = px + N.xy * (u_depth_warp * 5.5);

    // ---- 1. WAITING TURBULENCE (billowing 3D aurora catching objects, 3 prismatic channels) ----
    float chSpread = 0.24 * spread;
    float wR = evalWaitingTurbulenceChannel(p, smoothDepth, edgeMask, N, q, turb, t,  chSpread, 1.00 + 0.22 * spread);
    float wG = evalWaitingTurbulenceChannel(p, smoothDepth, edgeMask, N, q, turb, t,  0.0,      1.00);
    float wB = evalWaitingTurbulenceChannel(p, smoothDepth, edgeMask, N, q, turb, t, -chSpread, 1.00 - 0.20 * spread);

    // ---- 2. FINAL REVEAL WAVE ONLY (u_reveal >= 0.0): single smooth wave top -> bottom ----
    float isRevealing = step(-0.5, u_reveal);
    float rev = clamp(u_reveal, 0.0, 1.0);
    float prog = rev * rev * rev * (rev * (rev * 6.0 - 15.0) + 10.0);
    float revealSweepY = mix(1.28, -0.28, prog);
    float revealFade = smoothstep(0.0, 0.08, rev) * smoothstep(1.0, 0.84, rev);

    float revArch = 0.055 * sin(v_uv.x * 3.15 + t * 0.70)
                  + 0.032 * (turb - 0.5)
                  - smoothDepth * (u_depth_warp * 0.20)
                  + N.y * (u_depth_warp * 0.08);
    float signedY = v_uv.y - (revealSweepY + revArch);
    float belowMask = 1.0 - smoothstep(-0.15, 0.15, signedY);

    float rShift = 0.055 * spread;
    float rR = evalRevealWaveChannel(v_uv, smoothDepth, edgeMask, N, turb, revealSweepY, t,  rShift, 1.00 + 0.22 * spread, 0.145) * revealFade * isRevealing;
    float rG = evalRevealWaveChannel(v_uv, smoothDepth, edgeMask, N, turb, revealSweepY, t,  0.0,    1.00,                 0.140) * revealFade * isRevealing;
    float rB = evalRevealWaveChannel(v_uv, smoothDepth, edgeMask, N, turb, revealSweepY, t, -rShift, 1.00 - 0.20 * spread, 0.145) * revealFade * isRevealing;

    // Below the descending reveal wave, waiting turbulence keeps moving organically until swept away!
    float waitKeep = mix(fadeIn, belowMask, isRevealing);
    float eR = clamp(wR * waitKeep + rR * 1.15, 0.0, 1.32);
    float eG = clamp(wG * waitKeep + rG * 1.15, 0.0, 1.32);
    float eB = clamp(wB * waitKeep + rB * 1.15, 0.0, 1.32);
    float ePeak = max(max(eR, eG), eB);

    // Ultra-fine, razor-crisp micro-lens halftone dots + delicate sub-pixel prism shift
    vec2 subPx = normalize(vec2(N.x * 0.75 + 0.25, N.y * 0.75 - 0.65)) * (0.28 * clamp(spread, 0.0, 1.5));
    float dR = microLensDot(lensPx + subPx, u_dot_scale, eR);
    float dG = microLensDot(lensPx,         u_dot_scale, eG);
    float dB = microLensDot(lensPx - subPx, u_dot_scale, eB);

    // Rich prismatic RGB gradient (coral-red/amber + emerald-cyan + cobalt-blue/violet)
    float colorSat = clamp(0.48 + 0.52 * spread, 0.0, 1.0);
    float gradShift = 0.5 + 0.5 * sin(v_uv.x * 3.4 - t * 0.55 + turb * 2.2);
    vec3 tintR = mix(vec3(1.00, 0.96, 0.92), mix(vec3(1.00, 0.30, 0.24), vec3(1.00, 0.70, 0.20), 0.42 * gradShift), colorSat);
    vec3 tintG = mix(vec3(0.94, 1.00, 0.98), vec3(0.18, 0.95, 0.74), colorSat);
    vec3 tintB = mix(vec3(0.92, 0.95, 1.00), mix(vec3(0.30, 0.48, 1.00), vec3(0.76, 0.32, 1.00), 0.38 * (1.0 - gradShift)), colorSat);

    vec3 dotLayer = (tintR * (dR * eR)
                  +  tintG * (dG * eG)
                  +  tintB * (dB * eB)) * 0.76;

    vec3 sheenRgb = tintR * pow(clamp(eR * 0.84, 0.0, 1.0), 1.65)
                  + tintG * pow(clamp(eG * 0.84, 0.0, 1.0), 1.65)
                  + tintB * pow(clamp(eB * 0.84, 0.0, 1.0), 1.65);
    vec3 underSheen = sheenRgb * 0.22;

    vec2 edgeD = min(v_uv, 1.0 - v_uv);
    float frameSoft = smoothstep(0.0, 0.06, min(edgeD.x, edgeD.y));
    vec3 holoRgb = (dotLayer + underSheen) * (0.40 + 0.60 * frameSoft) * smoothstep(0.015, 0.14, ePeak);

    // ---- DEBUG VIEW 3: Effect Only ----
    if (u_debug_view >= 2.5) {
        fragColor = vec4(clamp(holoRgb * u_effect_opacity * 1.15, 0.0, 1.0), 1.0);
        return;
    }

    vec4 beforeSample = texture(u_before, v_uv);
    vec3 beforeBase = mix(vec3(0.06), beforeSample.rgb, beforeSample.a);

    // ---- NORMAL WAITING MODE (u_reveal < 0.0) ----
    if (u_reveal < -0.5) {
        vec3 waitingRgb = blendScreenHighlightSafe(beforeBase, holoRgb, u_effect_opacity);
        fragColor = vec4(waitingRgb, 1.0);
        return;
    }

    // ---- ZERO-LAG GPU REVEAL BLEND (u_before -> u_after directly in ONE opaque pass!) ----
    if (u_has_after > 0.5) {
        vec4 afterSample = texture(u_after, v_uv);
        vec3 afterBase = mix(vec3(0.06), afterSample.rgb, afterSample.a);
        vec3 baseMix = mix(afterBase, beforeBase, belowMask);
        vec3 finalReveal = blendScreenHighlightSafe(baseMix, holoRgb, u_effect_opacity);
        fragColor = vec4(finalReveal, 1.0);
        return;
    }

    vec3 waitPart = blendScreenHighlightSafe(beforeBase, holoRgb, u_effect_opacity);
    vec3 outRgb = waitPart * belowMask + holoRgb * (1.0 - belowMask) * u_effect_opacity;
    fragColor = vec4(clamp(outRgb, 0.0, 1.0), clamp(belowMask, 0.0, 1.0));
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
    if radius <= 0:
        return out
    for _ in range(passes):
        out = _box_blur_1d(_box_blur_1d(out, radius, axis=1), radius, axis=0)
    return out


def _guided_bilateral_blur(depth_2d, radius: int, eps: float = 0.020):
    """Fast O(N) edge-preserving Guided Filter on the depth map (pure NumPy)."""
    import numpy as np

    if radius <= 0:
        return depth_2d.astype(np.float32, copy=True)

    r = max(1, int(radius))
    mean_i = _smooth_blur(depth_2d, radius=r, passes=2)
    corr_ii = _smooth_blur(depth_2d * depth_2d, radius=r, passes=2)
    var_i = np.maximum(corr_ii - mean_i * mean_i, 0.0)

    a = var_i / (var_i + eps)
    b = mean_i - a * mean_i

    mean_a = _smooth_blur(a, radius=max(1, r // 2), passes=2)
    mean_b = _smooth_blur(b, radius=max(1, r // 2), passes=2)
    guided = mean_a * depth_2d + mean_b

    polish_r = max(1, int(round(r * 0.45)))
    return np.clip(_smooth_blur(guided, radius=polish_r, passes=2), 0.0, 1.0).astype(np.float32)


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


def _smoothstep_np(edge0: float, edge1: float, x):
    import numpy as np

    span = max(edge1 - edge0, 1e-4)
    t = np.clip((x - edge0) / span, 0.0, 1.0)
    return (t * t * (3.0 - 2.0 * t)).astype(np.float32)


def _compute_wide_scharr_normals(smooth_depth, step_px: int, normal_strength: float):
    """Pre-bake ultra-smooth 3D surface normals via wide-kernel 3x3 Scharr operator (offset 4..10)."""
    import numpy as np

    s = max(4, min(10, int(step_px)))
    p = np.pad(smooth_depth, s, mode="edge")
    h, w = smooth_depth.shape

    d_tl = p[2 * s : 2 * s + h, 0:w]
    d_t  = p[2 * s : 2 * s + h, s : s + w]
    d_tr = p[2 * s : 2 * s + h, 2 * s : 2 * s + w]
    d_l  = p[s : s + h,         0:w]
    d_r  = p[s : s + h,         2 * s : 2 * s + w]
    d_bl = p[0:h,               0:w]
    d_b  = p[0:h,               s : s + w]
    d_br = p[0:h,               2 * s : 2 * s + w]

    gx = (3.0 * d_tr + 10.0 * d_r + 3.0 * d_br) - (3.0 * d_tl + 10.0 * d_l + 3.0 * d_bl)
    gy = (3.0 * d_tl + 10.0 * d_t + 3.0 * d_tr) - (3.0 * d_bl + 10.0 * d_b + 3.0 * d_br)

    scale = float(normal_strength) * 0.145
    vx = -gx * scale
    vy = -gy * scale
    inv_len = 1.0 / np.sqrt(vx * vx + vy * vy + 1.0)
    nx = (vx * inv_len).astype(np.float32)
    ny = (vy * inv_len).astype(np.float32)
    grad_mag = np.sqrt(gx * gx + gy * gy).astype(np.float32)
    return nx, ny, grad_mag


def _decode_image_bytes_worker_safe(image_bytes: bytes, max_dim: int = _BEFORE_MAX_DIM):
    """Decode PNG/JPEG bytes to (w, h, flat_f32_rgba) safely on a background worker thread."""
    try:
        import numpy as np
        from PIL import Image

        with Image.open(io.BytesIO(image_bytes)) as raw:
            im = raw.convert("RGBA")
            im.thumbnail((max_dim, max_dim), Image.Resampling.BILINEAR)
            arr = np.asarray(im, dtype=np.float32)[::-1].copy() / 255.0
        h, w, _ = arr.shape
        return w, h, np.ascontiguousarray(np.clip(arr, 0.0, 1.0).ravel(), dtype=np.float32)
    except Exception:
        return None


def prepare_after_frame_bytes(image_bytes: bytes) -> None:
    """Call on a background worker thread right when AI bytes arrive (0 ms decode on main thread!)."""
    if not _state["active"] or not image_bytes:
        return
    decoded = _decode_image_bytes_worker_safe(image_bytes, max_dim=_BEFORE_MAX_DIM)
    if decoded is not None:
        _state["pending_after"] = decoded


def _load_rgba_array_blender_main_thread(image_path: str, max_dim: int = _FIELD_MAX_DIM):
    """Load an image into a bottom-to-top (h, w, 4) float32 array scaled to <= max_dim."""
    import numpy as np

    try:
        from PIL import Image

        with Image.open(image_path) as raw:
            if raw.mode in ("I", "I;16", "I;16B", "I;16L", "I;16N"):
                arr16 = np.asarray(raw, dtype=np.float32)
                norm = arr16 / max(float(arr16.max()), 65535.0)
                if max(norm.shape) > max_dim:
                    scale = float(max_dim) / float(max(norm.shape))
                    nh = max(32, int(round(norm.shape[0] * scale)))
                    nw = max(32, int(round(norm.shape[1] * scale)))
                    norm = _bilinear_resize_2d(norm, nh, nw)
                norm = norm[::-1].copy()
                rgba = np.ones((norm.shape[0], norm.shape[1], 4), dtype=np.float32)
                rgba[:, :, 0] = norm
                rgba[:, :, 1] = norm
                rgba[:, :, 2] = norm
                return rgba
            im = raw.convert("RGBA")
            im.thumbnail((max_dim, max_dim), Image.Resampling.BILINEAR)
            return np.asarray(im, dtype=np.float32)[::-1].copy() / 255.0
    except Exception:
        pass

    temp_img = None
    try:
        temp_img = bpy.data.images.load(image_path, check_existing=False)
        src_w, src_h = int(temp_img.size[0]), int(temp_img.size[1])
        if src_w <= 0 or src_h <= 0:
            return None
        scale = min(1.0, float(max_dim) / float(max(src_w, src_h)))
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


def _downsample_rgba_for_field(rgba_hi):
    import numpy as np

    h, w, _ = rgba_hi.shape
    if max(h, w) <= _FIELD_MAX_DIM:
        return rgba_hi
    scale = float(_FIELD_MAX_DIM) / float(max(h, w))
    out_w = max(32, int(round(w * scale)))
    out_h = max(32, int(round(h * scale)))
    chans = [_bilinear_resize_2d(rgba_hi[:, :, c], out_h, out_w) for c in range(4)]
    return np.stack(chans, axis=2)


def _extract_raw_closeness_from_depth_rgba(depth_rgba):
    """Convert a Blender Mist depth image (0=near black, 1=far white) into normalized 0..1 closeness (1=near)."""
    import numpy as np

    rgb = np.clip(depth_rgba[:, :, :3], 0.0, 1.0)
    mist = 0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2]

    d_far = float(np.percentile(mist, 98.5))
    d_near = float(np.percentile(mist, 1.5))
    span = max(d_far - d_near, 0.04)
    return np.clip((d_far - mist) / span, 0.0, 1.0).astype(np.float32)


def _extract_fallback_structural_depth(rgba_field):
    """Clean silhouette/dome depth proxy when editing an external photo with no 3D depth available."""
    import numpy as np

    h, w, _ = rgba_field.shape
    rgb = np.clip(rgba_field[:, :, :3], 0.0, 1.0)
    alpha = np.clip(rgba_field[:, :, 3], 0.0, 1.0)

    if float(alpha.min()) < 0.95:
        sil = alpha
    else:
        border = np.concatenate([rgb[0, :, :], rgb[-1, :, :], rgb[:, 0, :], rgb[:, -1, :]], axis=0)
        bg = np.median(border, axis=0)
        bdist = np.linalg.norm(border - bg[None, :], axis=1)
        spread = float(np.percentile(bdist, 90))
        cdist = np.linalg.norm(rgb - bg[None, None, :], axis=2)
        lo = max(0.03, spread * 1.35 + 0.02)
        hi = max(lo + 0.10, lo * 2.5)
        sil = np.clip((cdist - lo) / max(hi - lo, 0.05), 0.0, 1.0).astype(np.float32)

    coverage = float(np.mean(sil > 0.45))
    if 0.02 <= coverage <= 0.88:
        r_dom = max(8, int(round(min(h, w) * 0.07)))
        dome = _smooth_blur(sil, radius=r_dom, passes=3)
        return np.clip(sil * 0.45 + dome * 0.55, 0.0, 1.0).astype(np.float32)

    yy = np.linspace(-1.0, 1.0, h, dtype=np.float32)[:, None]
    xx = np.linspace(-1.0, 1.0, w, dtype=np.float32)[None, :]
    return np.clip(1.0 - 0.55 * (xx * xx + yy * yy), 0.0, 1.0).astype(np.float32)


def _bake_volume_map(raw_closeness, blur_radius: float, fg_bias: float, normal_strength: float):
    """Pre-bake ONE packed RGBA16F `volumeMap` texture strictly once per image / slider change."""
    import numpy as np

    h, w = raw_closeness.shape
    scale_factor = float(min(h, w)) / 256.0
    r_px = max(0, int(round(float(blur_radius) * scale_factor)))

    smooth_raw = _guided_bilateral_blur(raw_closeness, radius=r_px, eps=0.022)
    lo = float(max(0.0, min(0.82, fg_bias)))
    hi = float(min(1.0, max(lo + 0.18, 0.96)))
    smooth_depth = _smoothstep_np(lo * 0.65, hi, smooth_raw)

    step_px = max(4, min(10, int(round(4.0 + float(blur_radius) * 0.42))))
    nx, ny, grad_mag = _compute_wide_scharr_normals(smooth_depth, step_px=step_px, normal_strength=normal_strength)

    grad_hi = max(0.08, float(np.percentile(grad_mag, 96)))
    edge_mask = np.clip(grad_mag / grad_hi, 0.0, 1.0).astype(np.float32)
    edge_mask = _smooth_blur(edge_mask, radius=max(1, r_px // 2), passes=2)

    volume = np.stack([nx, ny, smooth_depth, edge_mask], axis=2)
    flat = np.ascontiguousarray(volume.ravel(), dtype=np.float32)
    return w, h, flat


def _read_shader_params() -> dict:
    """Read live holographic shader controls & debugView from Nanode Add-on Preferences."""
    params = dict(_DEFAULT_PARAMS)
    try:
        prefs_entry = bpy.context.preferences.addons.get(__package__)
        prefs = getattr(prefs_entry, "preferences", None) if prefs_entry else None
        if prefs is None:
            return params
        dbg_str = str(getattr(prefs, "effect_debug_view", "FINAL"))
        params["debug_view"] = _DEBUG_VIEW_MAP.get(dbg_str, 0)
        params["depth_blur_radius"] = float(getattr(prefs, "effect_depth_blur_radius", _DEFAULT_PARAMS["depth_blur_radius"]))
        params["normal_strength"] = float(getattr(prefs, "effect_normal_strength", _DEFAULT_PARAMS["normal_strength"]))
        params["depth_warp"] = float(getattr(prefs, "effect_depth_warp", _DEFAULT_PARAMS["depth_warp"]))
        params["foreground_bias"] = float(getattr(prefs, "effect_foreground_bias", _DEFAULT_PARAMS["foreground_bias"]))
        params["dot_scale"] = float(getattr(prefs, "effect_dot_scale", _DEFAULT_PARAMS["dot_scale"]))
        params["dispersion"] = float(getattr(prefs, "effect_dispersion", _DEFAULT_PARAMS["dispersion"]))
        params["effect_opacity"] = float(getattr(prefs, "effect_opacity", _DEFAULT_PARAMS["effect_opacity"]))
    except Exception:
        pass
    return params


def _ensure_shader_and_batch():
    """Create & cache GPUShader and unit-quad GPUBatch ONCE (zero per-frame allocations)."""
    if _state["shader"] is None:
        vert_out = gpu.types.GPUStageInterfaceInfo("nanode_holo_vol_iface")
        vert_out.smooth("VEC2", "v_uv")

        info = gpu.types.GPUShaderCreateInfo()
        info.vertex_in(0, "VEC2", "pos")
        info.vertex_in(1, "VEC2", "uv")
        info.vertex_out(vert_out)
        info.push_constant("MAT4", "u_mvp")
        info.push_constant("VEC2", "u_rect_origin")
        info.push_constant("VEC2", "u_rect_size")
        info.push_constant("FLOAT", "u_time")
        info.push_constant("FLOAT", "u_reveal")
        info.push_constant("FLOAT", "u_has_after")
        info.push_constant("FLOAT", "u_debug_view")
        info.push_constant("FLOAT", "u_depth_warp")
        info.push_constant("FLOAT", "u_foreground_bias")
        info.push_constant("FLOAT", "u_dot_scale")
        info.push_constant("FLOAT", "u_dispersion")
        info.push_constant("FLOAT", "u_effect_opacity")
        info.sampler(0, "FLOAT_2D", "u_volume_map")
        info.sampler(1, "FLOAT_2D", "u_before")
        info.sampler(2, "FLOAT_2D", "u_after")
        info.fragment_out(0, "VEC4", "fragColor")
        info.vertex_source(_VERTEX_SOURCE)
        info.fragment_source(_FRAGMENT_SOURCE)

        _state["shader"] = gpu.shader.create_from_info(info)

    if _state["quad_batch"] is None:
        unit_verts = ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0))
        unit_uvs = ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0))
        indices = ((0, 1, 2), (0, 2, 3))
        _state["quad_batch"] = batch_for_shader(
            _state["shader"], "TRIS", {"pos": unit_verts, "uv": unit_uvs}, indices=indices
        )

    return _state["shader"], _state["quad_batch"]


def _release_textures() -> None:
    """Explicitly drop references to GPU textures so VRAM is reclaimed immediately."""
    _state["volume_texture"] = None
    _state["before_texture"] = None
    _state["after_texture"] = None
    _state["has_after_texture"] = False
    _state["pending_volume"] = None
    _state["pending_before"] = None
    _state["pending_after"] = None


def _maybe_rebake_volume_map(params: dict) -> None:
    raw = _state["raw_depth_2d"]
    if raw is None:
        return
    key = (
        round(params["depth_blur_radius"], 2),
        round(params["foreground_bias"], 3),
        round(params["normal_strength"], 2),
    )
    if key == _state["prepass_key"] and (_state["volume_texture"] is not None or _state["pending_volume"] is not None):
        return
    _state["prepass_key"] = key
    _state["pending_volume"] = _bake_volume_map(
        raw,
        blur_radius=params["depth_blur_radius"],
        fg_bias=params["foreground_bias"],
        normal_strength=params["normal_strength"],
    )


def _ensure_textures(params: dict):
    _maybe_rebake_volume_map(params)

    pending_v = _state["pending_volume"]
    if pending_v is not None:
        w, h, flat_arr = pending_v
        _state["pending_volume"] = None
        _state["volume_texture"] = None
        try:
            buf = gpu.types.Buffer("FLOAT", w * h * 4, flat_arr)
            _state["volume_texture"] = gpu.types.GPUTexture((w, h), format="RGBA16F", data=buf)
        except Exception as exc:
            print(f"[NANO BANANA] RGBA16F volumeMap fallback: {exc}")
            buf = gpu.types.Buffer("FLOAT", w * h * 4, flat_arr)
            _state["volume_texture"] = gpu.types.GPUTexture((w, h), format="RGBA8", data=buf)

    pending_b = _state["pending_before"]
    if pending_b is not None:
        bw, bh, flat_f32 = pending_b
        _state["pending_before"] = None
        _state["before_texture"] = None
        try:
            buf_b = gpu.types.Buffer("FLOAT", bw * bh * 4, flat_f32)
            _state["before_texture"] = gpu.types.GPUTexture((bw, bh), format="RGBA8", data=buf_b)
        except Exception as exc:
            print(f"[NANO BANANA] Before texture upload skipped: {exc}")
            _state["before_texture"] = None

    pending_a = _state["pending_after"]
    if pending_a is not None:
        aw, ah, flat_a = pending_a
        _state["pending_after"] = None
        _state["after_texture"] = None
        _state["has_after_texture"] = False
        try:
            buf_a = gpu.types.Buffer("FLOAT", aw * ah * 4, flat_a)
            _state["after_texture"] = gpu.types.GPUTexture((aw, ah), format="RGBA8", data=buf_a)
            _state["has_after_texture"] = True
        except Exception as exc:
            print(f"[NANO BANANA] After texture upload skipped: {exc}")
            _state["after_texture"] = None
            _state["has_after_texture"] = False

    return _state["volume_texture"], _state["before_texture"], _state["after_texture"]


def _matches_target_image(img) -> bool:
    if img is None:
        return False
    if _state["match_render_result"] and getattr(img, "type", "") == "RENDER_RESULT":
        return True
    name = getattr(img, "name", "")
    return bool(name and name in _state["target_image_names"])


def _get_reveal_uniform() -> float:
    """
    Keep waiting animation smoothly moving during mode 0 AND mode 1 (hold while finalizing).
    Only switch to >= 0.0 when mode == 2 (after 1-frame warm-up absorbs texture upload).
    """
    mode = _state["reveal_mode"]
    if mode != 2:
        return -1.0
    if _state["reveal_armed"]:
        _state["reveal_armed"] = False
        _state["last_reveal_draw_time"] = time.perf_counter()
        _state["reveal_progress"] = 0.0
        return 0.0
    return float(_state["reveal_progress"])


def _resolve_active_image_editor_region(context):
    area = getattr(context, "area", None)
    if not area or area.type != _IMAGE_EDITOR:
        return None
    space = getattr(context, "space_data", None)
    if not space or space.type != _IMAGE_EDITOR:
        space = next((s for s in area.spaces if s.type == _IMAGE_EDITOR), None)
    if not space or not _matches_target_image(getattr(space, "image", None)):
        return None
    region = getattr(context, "region", None)
    if not region or region.type != "WINDOW":
        region = next((r for r in area.regions if r.type == "WINDOW"), None)
    return region


def _bind_and_draw_overlay(shader, quad_batch, region, params: dict, vol_tex, before_tex, after_tex) -> None:
    x0, y0 = region.view2d.view_to_region(0.0, 0.0, clip=False)
    x1, y1 = region.view2d.view_to_region(1.0, 1.0, clip=False)
    rect_w = float(x1 - x0)
    rect_h = float(y1 - y0)
    if abs(rect_w) < 2.0 or abs(rect_h) < 2.0:
        return

    mvp = gpu.matrix.get_projection_matrix() @ gpu.matrix.get_model_view_matrix()
    reveal_val = _get_reveal_uniform()
    has_after = bool(_state["has_after_texture"] and after_tex is not None)

    gpu.state.blend_set("NONE" if (reveal_val < -0.5 or has_after) else "ALPHA_PREMULT")
    shader.bind()
    shader.uniform_float("u_mvp", mvp)
    shader.uniform_float("u_rect_origin", (float(x0), float(y0)))
    shader.uniform_float("u_rect_size", (rect_w, rect_h))
    shader.uniform_float("u_time", float(time.perf_counter() - _state["start_time"]))
    shader.uniform_float("u_reveal", reveal_val)
    shader.uniform_float("u_has_after", 1.0 if has_after else 0.0)
    shader.uniform_float("u_debug_view", float(params["debug_view"]))
    shader.uniform_float("u_depth_warp", float(params["depth_warp"]))
    shader.uniform_float("u_foreground_bias", float(params["foreground_bias"]))
    shader.uniform_float("u_dot_scale", float(params["dot_scale"]))
    shader.uniform_float("u_dispersion", float(params["dispersion"]))
    shader.uniform_float("u_effect_opacity", float(params["effect_opacity"]))
    shader.uniform_sampler("u_volume_map", vol_tex)
    shader.uniform_sampler("u_before", before_tex)
    shader.uniform_sampler("u_after", after_tex if has_after else before_tex)
    quad_batch.draw(shader)
    gpu.state.blend_set("NONE")


def _draw_callback():
    if not _state["active"]:
        return

    params = _read_shader_params()
    if params["debug_view"] in (0, 3) and params["effect_opacity"] <= 0.001 and _state["reveal_mode"] != 2:
        return

    region = _resolve_active_image_editor_region(bpy.context)
    if not region:
        return

    try:
        vol_tex, before_tex, after_tex = _ensure_textures(params)
        if vol_tex is None or before_tex is None:
            return
        shader, quad_batch = _ensure_shader_and_batch()
        _bind_and_draw_overlay(shader, quad_batch, region, params, vol_tex, before_tex, after_tex)
    except Exception as exc:
        print(f"[NANO BANANA] GPU overlay draw skipped: {exc}")


def _iter_image_editor_areas():
    wm = bpy.context.window_manager
    if not wm:
        return
    for win in wm.windows:
        for area in win.screen.areas:
            if area.type == _IMAGE_EDITOR:
                yield area


def _tag_matching_editor_window_regions(area) -> None:
    space = next((s for s in area.spaces if s.type == _IMAGE_EDITOR), None)
    if space is None or not _matches_target_image(getattr(space, "image", None)):
        return
    for region in area.regions:
        if region.type == "WINDOW":
            region.tag_redraw()


def _tag_image_editors_redraw():
    """Tag ONLY the WINDOW region of matching IMAGE_EDITOR areas (skips headers, N-panels & 3D viewports)."""
    try:
        for area in _iter_image_editor_areas():
            _tag_matching_editor_window_regions(area)
    except Exception:
        pass


def _deactivate_now_main_thread():
    cb = _state.get("on_reveal_done")
    _state["on_reveal_done"] = None
    _state["active"] = False
    _state["reveal_mode"] = 0
    _release_textures()
    _state["target_image_names"] = set()
    if _state["draw_handler"] is not None:
        try:
            bpy.types.SpaceImageEditor.draw_handler_remove(_state["draw_handler"], "WINDOW")
        except Exception:
            pass
        _state["draw_handler"] = None
    # Force a clean final redraw of all Image Editors so the native full-res image shows crisply
    try:
        for area in _iter_image_editor_areas():
            area.tag_redraw()
    except Exception:
        pass
    if callable(cb):
        try:
            cb()
        except Exception as exc:
            print(f"[NANO BANANA] Deferred post-reveal callback error: {exc}")


def _redraw_timer():
    if not _state["active"]:
        _state["timer_registered"] = False
        return None

    mode = _state["reveal_mode"]
    now = time.perf_counter()
    if mode == 1 and (now - _state["hold_start_time"]) > _HOLD_TIMEOUT_SECONDS:
        _deactivate_now_main_thread()
        _state["timer_registered"] = False
        return None
    if mode == 2:
        if not _state["reveal_armed"] and _state["last_reveal_draw_time"] > 0.0:
            dt = max(0.0, min(now - _state["last_reveal_draw_time"], 1.0 / 30.0))
            _state["last_reveal_draw_time"] = now
            _state["reveal_progress"] = min(1.0, _state["reveal_progress"] + dt / _REVEAL_DURATION)
        if _state["reveal_progress"] >= 1.0 or (now - _state["reveal_start_time"]) >= _REVEAL_DURATION + 2.5:
            _deactivate_now_main_thread()
            _state["timer_registered"] = False
            return None

    _tag_image_editors_redraw()
    return _FPS_INTERVAL


def _activate_on_main_thread(
    raw_depth_2d,
    volume_payload,
    prepass_key,
    before_payload,
    is_depth: bool = False,
    target_image_names: Optional[set[str]] = None,
    match_render_result: bool = True,
) -> None:
    _release_textures()
    _state["on_reveal_done"] = None
    _state["raw_depth_2d"] = raw_depth_2d
    _state["prepass_key"] = prepass_key
    _state["pending_volume"] = volume_payload
    _state["pending_before"] = before_payload
    _state["is_depth"] = bool(is_depth)
    _state["match_render_result"] = bool(match_render_result)
    _state["target_image_names"] = set(target_image_names or set())
    _state["reveal_mode"] = 0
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


def is_animation_enabled() -> bool:
    """Read user toggle from Nanode Add-on Preferences (default True)."""
    try:
        prefs = bpy.context.preferences.addons.get(__package__)
        if prefs and hasattr(prefs, "preferences"):
            return bool(getattr(prefs.preferences, "enable_render_animation", True))
    except Exception:
        pass
    return True


def start_overlay_main_thread(
    image_path: str,
    is_depth: bool = False,
    target_image_names: Optional[set[str]] = None,
    match_render_result: bool = True,
    depth_image_path: Optional[str] = None,
) -> None:
    """Call on Blender's main thread when starting F12 render or Image Editor AI edit."""
    if not is_animation_enabled():
        return
    if not image_path or not os.path.isfile(image_path):
        return
    try:
        import numpy as np

        rgba_hi = _load_rgba_array_blender_main_thread(image_path, max_dim=_BEFORE_MAX_DIM)
        if rgba_hi is None:
            return
        bh, bw, _ = rgba_hi.shape
        aspect = float(bw) / max(1.0, float(bh))
        before_f32 = np.ascontiguousarray(np.clip(rgba_hi, 0.0, 1.0).ravel(), dtype=np.float32)

        raw_depth_2d = None
        if is_depth:
            rgba_field = _downsample_rgba_for_field(rgba_hi)
            raw_depth_2d = _extract_raw_closeness_from_depth_rgba(rgba_field)
            _state["cached_depth_aspect"] = aspect
        elif depth_image_path and os.path.isfile(depth_image_path):
            depth_rgba = _load_rgba_array_blender_main_thread(depth_image_path, max_dim=_FIELD_MAX_DIM)
            if depth_rgba is not None:
                raw_depth_2d = _extract_raw_closeness_from_depth_rgba(depth_rgba)
                _state["cached_depth_aspect"] = aspect

        if raw_depth_2d is None and _state["raw_depth_2d"] is not None:
            if abs(_state["cached_depth_aspect"] - aspect) < 0.05:
                raw_depth_2d = _state["raw_depth_2d"]

        if raw_depth_2d is None:
            rgba_field = _downsample_rgba_for_field(rgba_hi)
            raw_depth_2d = _extract_fallback_structural_depth(rgba_field)

        params = _read_shader_params()
        key = (
            round(params["depth_blur_radius"], 2),
            round(params["foreground_bias"], 3),
            round(params["normal_strength"], 2),
        )
        volume = _bake_volume_map(
            raw_depth_2d,
            blur_radius=params["depth_blur_radius"],
            fg_bias=params["foreground_bias"],
            normal_strength=params["normal_strength"],
        )

        _activate_on_main_thread(
            raw_depth_2d,
            volume,
            key,
            (bw, bh, before_f32),
            is_depth=is_depth,
            target_image_names=target_image_names,
            match_render_result=match_render_result,
        )
    except Exception as exc:
        print(f"[NANO BANANA] Could not start GPU render overlay: {exc}")


def hold_before_frame() -> None:
    """Keep the holographic wave smoothly moving while finalizing image swap (never freezes!)."""
    if not _state["active"]:
        return
    _state["hold_start_time"] = time.perf_counter()
    _state["reveal_mode"] = 1


def trigger_reveal_transition(
    target_image_names: Optional[set[str]] = None,
    match_render_result: bool = False,
    on_complete: Optional[Callable[[], None]] = None,
) -> None:
    """Launch the smooth top-to-bottom holographic reveal wave (zero main-thread stalls)."""
    if not _state["active"]:
        if callable(on_complete):
            on_complete()
        return

    def _begin_reveal():
        if not _state["active"]:
            if callable(on_complete):
                on_complete()
            return
        if target_image_names:
            _state["target_image_names"] = set(target_image_names)
        _state["match_render_result"] = bool(match_render_result)
        _state["on_reveal_done"] = on_complete
        _state["reveal_start_time"] = time.perf_counter()
        _state["reveal_armed"] = True
        _state["reveal_progress"] = 0.0
        _state["last_reveal_draw_time"] = 0.0
        _state["reveal_mode"] = 2
        if not _state["timer_registered"]:
            _state["timer_registered"] = True
            bpy.app.timers.register(_redraw_timer, first_interval=0.0)
        _tag_image_editors_redraw()

    import threading

    if threading.current_thread() is threading.main_thread():
        _begin_reveal()
    else:
        from . import threading_utils

        threading_utils.execute_in_main_thread(_begin_reveal)


def stop_overlay() -> None:
    """Immediately deactivate GPU overlay and release textures (safe from any thread)."""
    _state["active"] = False
    _state["reveal_mode"] = 0
    _state["on_reveal_done"] = None
    _state["pending_volume"] = None
    _state["pending_before"] = None
    _state["pending_after"] = None

    try:
        import threading

        if threading.current_thread() is threading.main_thread():
            _deactivate_now_main_thread()
        else:
            from . import threading_utils

            threading_utils.execute_in_main_thread(_deactivate_now_main_thread)
    except Exception:
        _state["active"] = False


def cleanup() -> None:
    """Full teardown on scene close or add-on unregister (frees all GPU textures, batch & shader)."""
    _deactivate_now_main_thread()
    _state["raw_depth_2d"] = None
    _state["prepass_key"] = None
    _state["quad_batch"] = None
    _state["shader"] = None
