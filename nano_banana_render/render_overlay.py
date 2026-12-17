"""
Real-time 60 FPS Holographic Halftone + Chromatic Dispersion GPU Overlay
for Nanode AI Rendering & Image Editor Editing.

Pipeline:
  1. Depth Pre-Pass (Pure 3D Depth — never raw photo luminance for volume):
     - Uses the true camera Mist depth map (captured automatically in BOTH Depth and Eevee modes,
       and cached for follow-up Image Editor edits; falls back to soft silhouette potential only
       when editing an unrelated external image with no 3D depth available).
     - Edge-preserving separable bilateral blur + wide Gaussian macro-volume blur + smoothstep
       foreground contrast remap (`depthBlurRadius`, `foregroundBias`).
     - Re-baked on demand (~8 ms in pure NumPy) only when `depthBlurRadius` or `foregroundBias`
       changes; 0 ms CPU per frame at 60 FPS.
  2. Wide-Kernel 3D Normals (GLSL):
     - 3x3 Scharr operator on `smoothDepth` sampled at 4-10 texels (`normalStrength`) for zero
       stair-stepping and silky light wrapping across 3D surfaces.
  3. Curved Wave Motion & Two-Layer 3D Catch (GLSL):
     - `wavePhase = dot(p, lightDir) + gentleArc + smoothDepth * depthWarp + dot(N.xy, lightDir) * normalWarp - t`
     - Layer A: broad high-roughness GGX/Blinn-Phong specular rolling across convex forms.
     - Layer B: soft Fresnel + depth-gradient rim catch lingering gently along silhouettes.
  4. Micro-Lens Halftone + Prismatic Chromatic Dispersion + Highlight-Safe Screen Blend:
     - Diagonally rotated micro-lens dot matrix (`dotScale`) modulated smoothly by wave intensity.
     - R/G/B chromatic shift along the normal vector (`dispersion`) — cyan, magenta, warm gold edges.
     - Screen / soft-additive blend over `u_before` with highlight protection (`effectOpacity`).
  5. Live Debug Views & Uniforms:
     - `debugView`: Final (0), Smoothed Depth (1), Normals (2), Effect Only (3).
"""

from __future__ import annotations

from array import array
import os
import time
from typing import Optional

import bpy
import gpu
from gpu_extras.batch import batch_for_shader


_FIELD_MAX_DIM = 320
_BEFORE_MAX_DIM = 1280
_FPS_INTERVAL = 1.0 / 60.0
_REVEAL_DURATION = 0.95
_HOLD_TIMEOUT_SECONDS = 3.5
_IMAGE_EDITOR = "IMAGE_EDITOR"

_DEFAULT_PARAMS = {
    "debug_view": 0,          # 0=Final, 1=Smoothed Depth, 2=Normals, 3=Effect Only
    "depth_blur_radius": 6.0,
    "normal_strength": 2.4,
    "depth_warp": 0.75,
    "foreground_bias": 0.18,
    "dot_scale": 6.5,
    "dispersion": 0.55,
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
    "reveal_mode": 0,          # 0 = waiting hologram, 1 = hold before frame, 2 = top->bottom reveal
    "hold_start_time": 0.0,
    "reveal_start_time": 0.0,
    "raw_depth_2d": None,      # cached (h, w) float32 closeness in [0, 1] for live pre-pass rebuild
    "cached_depth_aspect": 0.0,
    "prepass_key": None,       # (round(blur, 2), round(fg_bias, 3))
    "pending_field": None,     # (w, h, contiguous_float32_1d)
    "pending_before": None,    # (w, h, contiguous_float32_1d)
    "texture": None,           # gpu.types.GPUTexture (u_field)
    "before_texture": None,    # gpu.types.GPUTexture (u_before)
    "tex_size": (256, 256),
    "shader": None,            # gpu.types.GPUShader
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
// Smooth 2D micro-lens dot matrix (rotated diagonally, zero harsh aliasing)
float microDot(vec2 px, float pitch, float radiusNorm) {
    // 26-degree diagonal rotation (matches holographic micro-lens screen)
    const mat2 rot = mat2(0.898794, -0.438371, 0.438371, 0.898794);
    vec2 g = (rot * px) / max(pitch, 2.0);
    vec2 cell = fract(g) - 0.5;
    float d = length(cell);
    float r = clamp(radiusNorm, 0.04, 0.44);
    float aa = max(0.08, 0.65 / max(pitch, 2.0));
    return 1.0 - smoothstep(max(0.0, r - aa), r + aa, d);
}

// Compute wide-kernel 3x3 Scharr surface normal from smoothed depth (offset 4..10 texels)
vec3 computeWideNormal(vec2 uv, float stepTexels, float strength) {
    vec2 s = u_field_texel * stepTexels;
    float dTL = texture(u_field, clamp(uv + vec2(-s.x,  s.y), vec2(0.0), vec2(1.0))).r;
    float dT  = texture(u_field, clamp(uv + vec2( 0.0,  s.y), vec2(0.0), vec2(1.0))).r;
    float dTR = texture(u_field, clamp(uv + vec2( s.x,  s.y), vec2(0.0), vec2(1.0))).r;
    float dL  = texture(u_field, clamp(uv + vec2(-s.x,  0.0), vec2(0.0), vec2(1.0))).r;
    float dR  = texture(u_field, clamp(uv + vec2( s.x,  0.0), vec2(0.0), vec2(1.0))).r;
    float dBL = texture(u_field, clamp(uv + vec2(-s.x, -s.y), vec2(0.0), vec2(1.0))).r;
    float dB  = texture(u_field, clamp(uv + vec2( 0.0, -s.y), vec2(0.0), vec2(1.0))).r;
    float dBR = texture(u_field, clamp(uv + vec2( s.x, -s.y), vec2(0.0), vec2(1.0))).r;

    float gx = (3.0 * dTR + 10.0 * dR + 3.0 * dBR) - (3.0 * dTL + 10.0 * dL + 3.0 * dBL);
    float gy = (3.0 * dTL + 10.0 * dT + 3.0 * dTR) - (3.0 * dBL + 10.0 * dB + 3.0 * dBR);
    float scale = strength * 0.145;
    return normalize(vec3(-gx * scale, -gy * scale, 1.0));
}

// Evaluate the smooth two-layer holographic light intensity at a given UV & phase shift
float evalWaveIntensity(
    vec2 uv,
    vec2 p,
    vec3 N,
    vec2 lightDir,
    vec2 orthoDir,
    float t,
    float phaseOffset
) {
    vec4 fld = texture(u_field, clamp(uv, vec2(0.0), vec2(1.0)));
    float smoothDepth = fld.r;
    float wideDepth = fld.g;
    float fgMask = fld.b;
    float depthRim = fld.a;

    // Gentle low-frequency arc curvature (silky curved ribbon, zero sharp noise edges)
    float orthoCoord = dot(p - vec2(0.5), orthoDir);
    float arc = 0.17 * sin(orthoCoord * 2.15 + t * 0.42)
              + 0.07 * cos(orthoCoord * 3.35 - t * 0.28)
              + 0.05 * wideDepth;

    // Exact depth + normal warped wave phase
    float normalWarp = u_depth_warp * 0.58;
    float wavePhase = dot(p, lightDir) + arc
                    + smoothDepth * u_depth_warp
                    + dot(N.xy, lightDir) * normalWarp
                    - t * 0.36
                    + phaseOffset;

    // Broad, smooth primary & subtle secondary harmonic ribbon (zero hard cutoff!)
    float bandMain = exp(-pow(sin(wavePhase * 3.14159265) * 1.38, 2.0));
    float bandSub = exp(-pow(sin((wavePhase * 0.72 + 0.35) * 3.14159265) * 1.65, 2.0)) * 0.34;
    float ribbon = clamp(bandMain + bandSub * (0.45 + 0.55 * fgMask), 0.0, 1.15);

    // Layer A: Broad high-roughness Blinn-Phong / GGX-style specular rolling over convex 3D forms
    float sweepAng = sin(wavePhase * 3.14159265) * 0.75;
    vec3 L = normalize(vec3(lightDir * (0.62 + 0.25 * sweepAng) + orthoDir * 0.18, 0.78));
    vec3 V = vec3(0.0, 0.0, 1.0);
    vec3 H = normalize(L + V);
    float ndh = max(dot(N, H), 0.0);
    float broadSpec = pow(ndh, 6.5) * 0.72 + pow(ndh, 16.0) * 0.38;

    // Layer B: Soft Fresnel / rim highlight lingering slightly behind the wave on silhouettes & curves
    float fresnel = pow(clamp(1.0 - N.z, 0.0, 1.0), 1.65);
    float rimTrail = exp(-pow(sin((wavePhase - 0.10) * 3.14159265) * 1.25, 2.0));
    float rimCatch = clamp(fresnel * 0.85 + depthRim * 0.65, 0.0, 1.0) * (0.28 + 0.72 * rimTrail);

    // Smooth depth falloff: strong wrap on foreground 3D objects, gentle atmospheric fade in background
    float fgBiasMask = smoothstep(clamp(u_foreground_bias * 0.5, 0.0, 0.7), min(1.0, u_foreground_bias * 0.5 + 0.35), smoothDepth);
    float combinedFg = clamp(fgMask * 0.65 + fgBiasMask * 0.35, 0.0, 1.0);
    float depthPresence = mix(0.20, 1.0, combinedFg);
    float bodyLight = ribbon * (0.52 + 0.62 * broadSpec) * depthPresence;
    float edgeLight = rimCatch * (0.25 + 0.75 * combinedFg) * 0.68;

    return clamp(bodyLight + edgeLight, 0.0, 1.25);
}

// Compute the full holographic halftone + chromatic dispersion RGB layer at v_uv
vec3 evalHologramRGB(
    vec2 uv,
    vec2 p,
    vec2 px,
    vec3 N,
    vec2 lightDir,
    vec2 orthoDir,
    float t,
    float aspect
) {
    // Chromatic dispersion vector follows surface normal + subtle wave direction
    vec2 dispVec = N.xy * 0.78 + lightDir * 0.22;
    float dispLen = length(dispVec);
    vec2 dispDir = (dispLen > 0.001) ? (dispVec / dispLen) : lightDir;
    vec2 uvShift = dispDir * (u_dispersion * 0.012) * vec2(1.0 / max(aspect, 0.25), 1.0);
    float phaseShift = u_dispersion * 0.068;

    float iR = evalWaveIntensity(uv + uvShift, p, N, lightDir, orthoDir, t,  phaseShift);
    float iG = evalWaveIntensity(uv,           p, N, lightDir, orthoDir, t,  0.0);
    float iB = evalWaveIntensity(uv - uvShift, p, N, lightDir, orthoDir, t, -phaseShift);

    float iAvg = (iR + iG + iB) * 0.333333;

    // Slight prismatic sub-pixel dot shift along dispDir (creates authentic micro-lens RGB fringes)
    vec2 dotShiftPx = dispDir * (u_dot_scale * 0.22 * clamp(u_dispersion, 0.0, 1.6));
    float rR = mix(0.06, 0.36, smoothstep(0.03, 0.95, iR));
    float rG = mix(0.06, 0.36, smoothstep(0.03, 0.95, iG));
    float rB = mix(0.06, 0.36, smoothstep(0.03, 0.95, iB));

    float dR = microDot(px + dotShiftPx, u_dot_scale, rR);
    float dG = microDot(px,              u_dot_scale, rG);
    float dB = microDot(px - dotShiftPx, u_dot_scale, rB);

    // Soft chromatic tint on slopes (warm gold / magenta / cyan) converging to pearl-white at wave peak
    float slope = clamp(1.0 - N.z, 0.0, 1.0);
    float dispTint = clamp(u_dispersion * (0.45 + 0.55 * slope), 0.0, 1.2);
    vec3 tintR = mix(vec3(1.00, 0.98, 0.95), vec3(1.00, 0.78, 0.42), 0.45 * dispTint); // warm gold/rose
    vec3 tintG = mix(vec3(0.96, 1.00, 0.98), vec3(0.45, 0.96, 0.92), 0.40 * dispTint); // crisp cyan-mint
    vec3 tintB = mix(vec3(0.95, 0.97, 1.00), vec3(0.76, 0.46, 1.00), 0.48 * dispTint); // luminous magenta-violet

    float maskR = smoothstep(0.025, 0.22, iR);
    float maskG = smoothstep(0.025, 0.22, iG);
    float maskB = smoothstep(0.025, 0.22, iB);

    // Micro-lens dot matrix layer (dominant visual signature from reference)
    vec3 dotLayer = (tintR * (dR * iR * maskR)
                  +  tintG * (dG * iG * maskG)
                  +  tintB * (dB * iB * maskB)) * 0.62;

    // Silky luminous under-sheen so the wave reads as a smooth continuous curved ribbon
    vec3 sheenColor = vec3(iR, iG, iB) * mix(vec3(0.86, 0.89, 0.96), vec3(0.96, 0.88, 0.92), 0.35 * slope);
    vec3 underSheen = pow(clamp(sheenColor * 0.82, 0.0, 1.0), vec3(1.55)) * 0.30;

    // Smooth rounded frame edge falloff (no hard rectangular cutoff)
    vec2 edgeD = min(uv, 1.0 - uv);
    float frameSoft = smoothstep(0.0, 0.065, min(edgeD.x, edgeD.y));
    float softEnv = (0.35 + 0.65 * frameSoft) * smoothstep(0.015, 0.16, iAvg);

    return (dotLayer + underSheen) * softEnv;
}

// Highlight-safe Screen / Soft Additive blend over the original photo (prevents blowing out whites)
vec3 blendScreenHighlightSafe(vec3 baseRgb, vec3 fxRgb, float opacity) {
    float baseLum = dot(baseRgb, vec3(0.2126, 0.7152, 0.0722));
    // Protect bright/white photo areas from overexposure while keeping shadows & midtones vibrant
    float highlightGuard = 1.0 - smoothstep(0.62, 0.98, baseLum) * 0.62;
    vec3 safeFx = clamp(fxRgb * opacity * highlightGuard, 0.0, 1.0);
    vec3 screened = 1.0 - (1.0 - baseRgb) * (1.0 - safeFx);
    vec3 softAdd = baseRgb + safeFx * (0.45 * (1.0 - baseRgb));
    return clamp(mix(screened, softAdd, 0.22), 0.0, 1.0);
}

void main() {
    vec4 fld = texture(u_field, v_uv);
    float smoothDepth = fld.r;
    float fgMask = fld.b;

    float wideStep = clamp(4.0 + u_depth_blur_radius * 0.45, 4.0, 10.0);
    vec3 N = computeWideNormal(v_uv, wideStep, u_normal_strength);

    // ---- DEBUG VIEWS (1 = Smoothed Depth, 2 = Normals) ----
    if (u_debug_view > 0.5 && u_debug_view < 1.5) {
        // Smoothed Depth + subtle warm amber highlight showing foregroundBias mask
        vec3 depthVis = mix(vec3(smoothDepth), vec3(smoothDepth * 1.05, smoothDepth * 0.88, smoothDepth * 0.42), fgMask * 0.35);
        fragColor = vec4(clamp(depthVis, 0.0, 1.0), 1.0);
        return;
    }
    if (u_debug_view >= 1.5 && u_debug_view < 2.5) {
        vec3 normVis = clamp(N * 0.5 + 0.5, 0.0, 1.0);
        fragColor = vec4(normVis, 1.0);
        return;
    }

    float t = u_time;
    float fadeIn = smoothstep(0.0, 0.32, t);
    vec2 rectSafe = max(u_rect_size, vec2(1.0));
    float aspect = rectSafe.x / rectSafe.y;
    vec2 p = vec2(v_uv.x * aspect, v_uv.y);
    vec2 px = v_uv * rectSafe;

    // Diagonal curved sweep direction
    vec2 lightDir = normalize(vec2(0.76, -0.65));
    vec2 orthoDir = vec2(-lightDir.y, lightDir.x);

    vec3 holoRgb = evalHologramRGB(v_uv, p, px, N, lightDir, orthoDir, t, aspect);

    // ---- DEBUG VIEW 3: EFFECT ONLY (pure dark canvas like reference) ----
    if (u_debug_view >= 2.5) {
        vec3 effectOnly = clamp(holoRgb * u_effect_opacity * fadeIn * 1.15, 0.0, 1.0);
        fragColor = vec4(effectOnly, 1.0);
        return;
    }

    // Sample original pre-render / photo frame for accurate highlight-safe Screen blending
    vec4 beforeSample = texture(u_before, v_uv);
    vec3 beforeBase = mix(vec3(0.06), beforeSample.rgb, beforeSample.a);
    vec3 finalWaiting = blendScreenHighlightSafe(beforeBase, holoRgb, u_effect_opacity * fadeIn);

    // ---- NORMAL WAITING MODE (u_reveal < 0.0) ----
    if (u_reveal < -0.5) {
        // Output full composited photo + highlight-safe Screen holographic wave (premultiplied alpha = 1.0)
        fragColor = vec4(finalWaiting, 1.0);
        return;
    }

    // ---- SMOOTH TOP-TO-BOTTOM HOLOGRAPHIC REVEAL WAVE (u_reveal in [0.0, 1.0]) ----
    float rev = clamp(u_reveal, 0.0, 1.0);
    float prog = rev * rev * (3.0 - 2.0 * rev);
    float baseSweepY = mix(1.16, -0.18, prog);

    // Smoothly curved reveal front guided by smoothDepth (zero harsh noise edges!)
    float frontCurve = 0.045 * sin(v_uv.x * 3.8 - t * 1.6)
                     - 0.032 * smoothDepth
                     + 0.018 * N.y;
    float waveFrontY = baseSweepY + frontCurve;
    float signedY = v_uv.y - waveFrontY; // >0 = above wave (new AI image revealed), <0 = below (old image)

    float belowMask = 1.0 - smoothstep(-0.048, 0.056, signedY);

    // Silky micro-dot holographic crest gliding across the reveal boundary
    float waveIO = smoothstep(0.0, 0.08, rev) * smoothstep(1.0, 0.84, rev);
    float crestEnv = (exp(-pow(signedY * 12.0, 2.0)) * 1.15
                    + exp(-pow(max(signedY, 0.0) * 6.5, 2.0)) * 0.55) * waveIO;
    float cDot = microDot(px, u_dot_scale, mix(0.08, 0.38, clamp(crestEnv, 0.0, 1.0)));
    vec3 crestColor = mix(vec3(0.55, 0.92, 1.00), vec3(1.00, 0.80, 0.34), 0.5 + 0.5 * sin(v_uv.x * 4.5 + t));
    vec3 sweepGlow = crestColor * crestEnv * (0.28 + 0.72 * cDot) * u_effect_opacity;

    vec3 outRgb = finalWaiting * belowMask + sweepGlow;
    float outAlpha = clamp(belowMask, 0.0, 1.0);
    fragColor = vec4(clamp(outRgb, 0.0, 1.0), outAlpha);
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


def _guided_bilateral_blur(depth_2d, radius: int, eps: float = 0.018):
    """
    Fast O(N) edge-preserving Guided Filter on the depth map (He et al. 2010, pure NumPy).
    Smooths micro-noise & stair-stepping while cleanly preserving major 3D object silhouettes.
    """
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

    # Final subtle Gaussian polish so wide-kernel normals have zero micro-kinks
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


def _compute_sobel_edges(field):
    import numpy as np

    p = np.pad(field, 1, mode="edge")
    gx = (
        -p[:-2, :-2] + p[:-2, 2:]
        - 2.0 * p[1:-1, :-2] + 2.0 * p[1:-1, 2:]
        - p[2:, :-2] + p[2:, 2:]
    )
    gy = (
        -p[:-2, :-2] - 2.0 * p[:-2, 1:-1] - p[:-2, 2:]
        + p[2:, :-2] + 2.0 * p[2:, 1:-1] + p[2:, 2:]
    )
    return np.sqrt(gx * gx + gy * gy)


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
    # Mist pass is grayscale: dark = close to camera, bright = far mist
    mist = 0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2]

    d_far = float(np.percentile(mist, 98.5))
    d_near = float(np.percentile(mist, 1.5))
    span = max(d_far - d_near, 0.04)
    return np.clip((d_far - mist) / span, 0.0, 1.0).astype(np.float32)


def _extract_fallback_structural_depth(rgba_field):
    """
    When editing an external image in Image Editor with no 3D depth map available,
    build a clean, ultra-smooth silhouette/dome depth proxy (NEVER raw noisy photo luminance!).
    """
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
        # Smooth dome-like volumetric depth inside the clean object silhouette
        r_dom = max(8, int(round(min(h, w) * 0.07)))
        dome = _smooth_blur(sil, radius=r_dom, passes=3)
        return np.clip(sil * 0.45 + dome * 0.55, 0.0, 1.0).astype(np.float32)

    # Full-frame photograph with no clear background separation: gentle radial studio dome
    yy = np.linspace(-1.0, 1.0, h, dtype=np.float32)[:, None]
    xx = np.linspace(-1.0, 1.0, w, dtype=np.float32)[None, :]
    radial = np.clip(1.0 - 0.55 * (xx * xx + yy * yy), 0.0, 1.0)
    return radial.astype(np.float32)


def _build_field_from_closeness(raw_closeness, blur_radius: float, fg_bias: float):
    """
    Depth Pre-Pass:
      1. Edge-preserving Guided/Bilateral blur (`blur_radius`) to remove micro-noise & stair-stepping
         while preserving large 3D silhouettes.
      2. Smoothstep contrast remap (`fg_bias`) separating foreground 3D forms from far background.
      3. Wide Gaussian macro-volume channel + smooth depth-gradient rim channel.
    Returns (w, h, contiguous_float32_rgba).
    """
    import numpy as np

    h, w = raw_closeness.shape
    scale_factor = float(min(h, w)) / 256.0
    r_px = max(0, int(round(float(blur_radius) * scale_factor)))

    # 1. Edge-preserving bilateral/guided smoothing
    smooth_raw = _guided_bilateral_blur(raw_closeness, radius=r_px, eps=0.022)

    # 2. Soft contrast curve (smoothstep remap by foregroundBias)
    lo = float(max(0.0, min(0.82, fg_bias)))
    hi = float(min(1.0, max(lo + 0.18, 0.96)))
    smooth_depth = _smoothstep_np(lo * 0.65, hi, smooth_raw)
    fg_mask = _smoothstep_np(lo, min(1.0, lo + 0.34), smooth_raw)

    # 3. Wider low-frequency volume potential for silky macro-bending
    r_wide = max(4, int(round(max(r_px, 4) * 1.9)))
    wide_depth = _smooth_blur(smooth_depth, radius=r_wide, passes=2)

    # 4. Smooth silhouette / occlusion rim from smoothed depth (zero 1px noise)
    grad = _compute_sobel_edges(smooth_depth)
    grad_hi = max(0.08, float(np.percentile(grad, 96)))
    depth_rim = np.clip((grad / grad_hi) * (0.25 + 0.75 * fg_mask), 0.0, 1.0).astype(np.float32)
    depth_rim = _smooth_blur(depth_rim, radius=max(1, r_px // 3), passes=1)

    field = np.stack([smooth_depth, wide_depth, fg_mask, depth_rim], axis=2)
    flat = np.ascontiguousarray(field.ravel(), dtype=np.float32)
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


def _ensure_shader():
    if _state["shader"] is not None:
        return _state["shader"]

    vert_out = gpu.types.GPUStageInterfaceInfo("nanode_holo_halftone_iface")
    vert_out.smooth("VEC2", "v_uv")

    info = gpu.types.GPUShaderCreateInfo()
    info.vertex_in(0, "VEC2", "pos")
    info.vertex_in(1, "VEC2", "uv")
    info.vertex_out(vert_out)
    info.push_constant("MAT4", "u_mvp")
    info.push_constant("FLOAT", "u_time")
    info.push_constant("FLOAT", "u_reveal")
    info.push_constant("VEC2", "u_rect_size")
    info.push_constant("VEC2", "u_field_texel")
    info.push_constant("FLOAT", "u_debug_view")
    info.push_constant("FLOAT", "u_depth_blur_radius")
    info.push_constant("FLOAT", "u_normal_strength")
    info.push_constant("FLOAT", "u_depth_warp")
    info.push_constant("FLOAT", "u_foreground_bias")
    info.push_constant("FLOAT", "u_dot_scale")
    info.push_constant("FLOAT", "u_dispersion")
    info.push_constant("FLOAT", "u_effect_opacity")
    info.sampler(0, "FLOAT_2D", "u_field")
    info.sampler(1, "FLOAT_2D", "u_before")
    info.fragment_out(0, "VEC4", "fragColor")
    info.vertex_source(_VERTEX_SOURCE)
    info.fragment_source(_FRAGMENT_SOURCE)

    shader = gpu.shader.create_from_info(info)
    _state["shader"] = shader
    return shader


def _maybe_rebuild_depth_prepass(params: dict) -> None:
    """If user adjusted depthBlurRadius or foregroundBias live, re-run the fast depth pre-pass."""
    raw = _state["raw_depth_2d"]
    if raw is None:
        return
    key = (round(params["depth_blur_radius"], 2), round(params["foreground_bias"], 3))
    if key == _state["prepass_key"] and (_state["texture"] is not None or _state["pending_field"] is not None):
        return
    _state["prepass_key"] = key
    _state["pending_field"] = _build_field_from_closeness(
        raw,
        blur_radius=params["depth_blur_radius"],
        fg_bias=params["foreground_bias"],
    )


def _ensure_textures(params: dict):
    _maybe_rebuild_depth_prepass(params)

    pending_f = _state["pending_field"]
    if pending_f is not None:
        w, h, flat_arr = pending_f
        _state["pending_field"] = None
        _state["tex_size"] = (w, h)
        try:
            buf = gpu.types.Buffer("FLOAT", w * h * 4, flat_arr)
            _state["texture"] = gpu.types.GPUTexture((w, h), format="RGBA16F", data=buf)
        except Exception as exc:
            print(f"[NANO BANANA] RGBA16F texture fallback: {exc}")
            buf = gpu.types.Buffer("FLOAT", w * h * 4, flat_arr)
            _state["texture"] = gpu.types.GPUTexture((w, h), format="RGBA8", data=buf)

    pending_b = _state["pending_before"]
    if pending_b is not None:
        bw, bh, flat_f32 = pending_b
        _state["pending_before"] = None
        try:
            buf_b = gpu.types.Buffer("FLOAT", bw * bh * 4, flat_f32)
            _state["before_texture"] = gpu.types.GPUTexture((bw, bh), format="RGBA8", data=buf_b)
        except Exception as exc:
            print(f"[NANO BANANA] Before texture upload skipped: {exc}")
            _state["before_texture"] = None

    return _state["texture"], _state["before_texture"]


def _matches_target_image(img) -> bool:
    if img is None:
        return False
    if _state["match_render_result"] and getattr(img, "type", "") == "RENDER_RESULT":
        return True
    name = getattr(img, "name", "")
    return bool(name and name in _state["target_image_names"])


def _compute_reveal_uniform() -> float:
    mode = _state["reveal_mode"]
    if mode == 0:
        return -1.0
    if mode == 1:
        return 0.0
    elapsed = time.perf_counter() - _state["reveal_start_time"]
    return max(0.0, min(1.0, elapsed / _REVEAL_DURATION))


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
    if not _matches_target_image(img):
        return

    region = getattr(context, "region", None)
    if not region or region.type != "WINDOW":
        region = next((r for r in area.regions if r.type == "WINDOW"), None)
    if not region:
        return

    try:
        params = _read_shader_params()
        tex, before_tex = _ensure_textures(params)
        if tex is None:
            return
        shader = _ensure_shader()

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
        reveal_val = _compute_reveal_uniform()
        if before_tex is None:
            return

        gpu.state.blend_set("ALPHA_PREMULT")
        shader.bind()
        shader.uniform_float("u_mvp", mvp)
        shader.uniform_float("u_time", float(time.perf_counter() - _state["start_time"]))
        shader.uniform_float("u_reveal", reveal_val)
        shader.uniform_float("u_rect_size", (rect_w, rect_h))
        shader.uniform_float("u_field_texel", (1.0 / max(1.0, float(tw)), 1.0 / max(1.0, float(th))))
        shader.uniform_float("u_debug_view", float(params["debug_view"]))
        shader.uniform_float("u_depth_blur_radius", float(params["depth_blur_radius"]))
        shader.uniform_float("u_normal_strength", float(params["normal_strength"]))
        shader.uniform_float("u_depth_warp", float(params["depth_warp"]))
        shader.uniform_float("u_foreground_bias", float(params["foreground_bias"]))
        shader.uniform_float("u_dot_scale", float(params["dot_scale"]))
        shader.uniform_float("u_dispersion", float(params["dispersion"]))
        shader.uniform_float("u_effect_opacity", float(params["effect_opacity"]))
        shader.uniform_sampler("u_field", tex)
        shader.uniform_sampler("u_before", before_tex)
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


def _deactivate_now_main_thread():
    _state["active"] = False
    _state["reveal_mode"] = 0
    _state["pending_field"] = None
    _state["pending_before"] = None
    _state["texture"] = None
    _state["before_texture"] = None
    _state["target_image_names"] = set()
    if _state["draw_handler"] is not None:
        try:
            bpy.types.SpaceImageEditor.draw_handler_remove(_state["draw_handler"], "WINDOW")
        except Exception:
            pass
        _state["draw_handler"] = None
    _tag_image_editors_redraw()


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
    if mode == 2 and (now - _state["reveal_start_time"]) >= _REVEAL_DURATION + 0.04:
        _deactivate_now_main_thread()
        _state["timer_registered"] = False
        return None

    _tag_image_editors_redraw()
    return _FPS_INTERVAL


def _activate_on_main_thread(
    raw_depth_2d,
    field,
    prepass_key,
    before_payload,
    is_depth: bool = False,
    target_image_names: Optional[set[str]] = None,
    match_render_result: bool = True,
) -> None:
    _state["raw_depth_2d"] = raw_depth_2d
    _state["prepass_key"] = prepass_key
    _state["pending_field"] = field
    _state["pending_before"] = before_payload
    _state["texture"] = None
    _state["before_texture"] = None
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
    """
    Call on Blender's main thread when starting F12 render or Image Editor AI edit.
    `depth_image_path`: optional true 3D depth map (Mist pass) so photo/Eevee renders
    get identical smooth 3D volume wrapping without relying on raw photo luminance.
    """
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

        # Reuse cached 3D depth map when editing a just-rendered image in Image Editor
        if raw_depth_2d is None and _state["raw_depth_2d"] is not None:
            if abs(_state["cached_depth_aspect"] - aspect) < 0.05:
                raw_depth_2d = _state["raw_depth_2d"]

        if raw_depth_2d is None:
            rgba_field = _downsample_rgba_for_field(rgba_hi)
            raw_depth_2d = _extract_fallback_structural_depth(rgba_field)

        params = _read_shader_params()
        key = (round(params["depth_blur_radius"], 2), round(params["foreground_bias"], 3))
        field = _build_field_from_closeness(
            raw_depth_2d,
            blur_radius=params["depth_blur_radius"],
            fg_bias=params["foreground_bias"],
        )

        _activate_on_main_thread(
            raw_depth_2d,
            field,
            key,
            (bw, bh, before_f32),
            is_depth=is_depth,
            target_image_names=target_image_names,
            match_render_result=match_render_result,
        )
    except Exception as exc:
        print(f"[NANO BANANA] Could not start GPU render overlay: {exc}")


def hold_before_frame() -> None:
    """Seamlessly pin the before-image + hologram on top while swapping the underlying image datablock."""
    if not _state["active"]:
        return
    _state["hold_start_time"] = time.perf_counter()
    _state["reveal_mode"] = 1


def trigger_reveal_transition(
    target_image_names: Optional[set[str]] = None,
    match_render_result: bool = False,
) -> None:
    """Launch the smooth top-to-bottom holographic halftone reveal wave over the new AI image."""
    if not _state["active"]:
        return

    def _begin_reveal():
        if not _state["active"]:
            return
        if target_image_names:
            _state["target_image_names"] = set(target_image_names)
        _state["match_render_result"] = bool(match_render_result)
        _state["reveal_start_time"] = time.perf_counter()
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
    _state["pending_field"] = None
    _state["pending_before"] = None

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
    """Full teardown on add-on unregister."""
    _state["shader"] = None
    _state["raw_depth_2d"] = None
    _deactivate_now_main_thread()
