"""
Real-time 60 FPS GPU Shader Overlay for Nanode AI Rendering & Image Editor Editing.

Architecture:
  1. Once per generation (~70-120ms CPU, zero PIL dependency), builds:
     - A compact <=288px 4-channel RGBA16F contour/volume field texture (`u_field`):
       * EEVEE / Image Editor mode:
           R = object silhouette mask
           G = silhouette boundary + internal 3D creases
           B = outer Euclidean distance (fast half-res Jump Flooding)
           A = smooth C-infinity silhouette potential (for aerodynamic streamline bending)
       * DEPTH / Mist mode:
           R = true 3D camera closeness (1.0 = nearest foreground, 0.0 = far mist)
           G = 3D depth-occlusion contours weighted by closeness
           B = outer Euclidean distance from nearest hero objects
           A = smooth 3D depth surface field (streamline bending + 3D relief)
     - A crisp <=1280px RGBA8 snapshot of the pre-render/before image (`u_before`) so when AI finishes,
       the shader can perform a zero-flicker, top-to-bottom turbulent Northern Lights reveal wave
       that smoothly unveils the finished AI image underneath.
  2. Renders ONE native-resolution GLSL quad via SpaceImageEditor POST_PIXEL draw handler at 60 FPS
     (OpenGL / Vulkan / Metal safe via GPUShaderCreateInfo).
     - Works seamlessly in BOTH the F12 Render Window (`Render Result` -> `Nano Banana Render`)
       AND Blender's Image Editor (Inpaint, Smart Points, Upscale, Style Transfer, Remove BG).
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
_BEFORE_MAX_DIM = 1280
_JFA_MAX_DIM = 96
_FPS_INTERVAL = 1.0 / 60.0
_REVEAL_DURATION = 0.95
_HOLD_TIMEOUT_SECONDS = 3.5
_IMAGE_EDITOR = "IMAGE_EDITOR"

_state: dict = {
    "active": False,
    "is_depth": False,
    "match_render_result": True,
    "target_image_names": set(),
    "start_time": 0.0,
    "reveal_mode": 0,          # 0 = waiting aurora, 1 = hold before frame, 2 = sweeping top->bottom reveal
    "hold_start_time": 0.0,
    "reveal_start_time": 0.0,
    "pending_field": None,     # (w, h, contiguous_float32_1d)
    "pending_before": None,    # (w, h, contiguous_uint8_1d)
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
    float a = 0.55;
    mat2 rot = mat2(0.80, -0.60, 0.60, 0.80);
    for (int i = 0; i < 3; i++) {
        v += a * vnoise(p);
        p = rot * p * 2.03 + vec2(1.7, 9.2);
        a *= 0.48;
    }
    return v;
}

float hexDot(vec2 p, float radius) {
    const vec2 s = vec2(1.0, 1.7320508);
    vec2 h = s * 0.5;
    vec2 a = mod(p, s) - h;
    vec2 b = mod(p - h, s) - h;
    vec2 gv = (dot(a, a) < dot(b, b)) ? a : b;
    float d = length(gv);
    return 1.0 - smoothstep(max(0.01, radius - 0.075), radius + 0.065, d);
}

void main() {
    vec4 fld = texture(u_field, v_uv);
    float ch0 = fld.r;      // EEVEE/Editor: objMask | DEPTH: closeness (1=near, 0=far)
    float edge = fld.g;     // Silhouette / 3D occlusion edges
    float distOut = fld.b;  // Euclidean distance outside foreground objects
    float smoothPot = fld.a;// Smooth potential / smooth 3D depth surface

    // Smooth obstacle normal & streamline tangent from potential field
    vec2 stepUv = u_field_texel * 4.0;
    float pR = texture(u_field, v_uv + vec2(stepUv.x, 0.0)).a;
    float pL = texture(u_field, v_uv - vec2(stepUv.x, 0.0)).a;
    float pU = texture(u_field, v_uv + vec2(0.0, stepUv.y)).a;
    float pD = texture(u_field, v_uv - vec2(0.0, stepUv.y)).a;
    vec2 grad = vec2(pL - pR, pD - pU);
    float gradMag = length(grad);
    vec2 normal = grad / max(gradMag, 0.001);
    vec2 tangent = vec2(-normal.y, normal.x);

    float t = u_time;
    float fadeIn = smoothstep(0.0, 0.35, t);
    float depthMode = u_is_depth;

    vec2 rectSafe = max(u_rect_size, vec2(1.0));
    float aspect = rectSafe.x / rectSafe.y;
    vec2 p = vec2(v_uv.x * aspect, v_uv.y);

    // Sweeping Northern Lights wind current entering from LEFT -> flying right-upward
    vec2 windDir = normalize(vec2(0.94, 0.34));
    float windSpeed = 0.52;

    // Smooth C-infinity fluid streamline bending around 3D obstacles / depth ridges (zero pinch seams!)
    float deflectWeight = mix(
        exp(-distOut * 1.9) * (0.25 + 0.75 * clamp(gradMag * 5.0, 0.0, 1.0)),
        (0.20 + 0.80 * ch0) * clamp(gradMag * 6.5, 0.0, 1.0),
        depthMode
    );
    float tangentFlow = dot(windDir, tangent);
    vec2 flowP = p
        + tangent * (tangentFlow * 0.42 * deflectWeight)
        + normal * (0.15 * deflectWeight)
        - windDir * (0.18 * smoothPot * mix(0.65, 1.15, depthMode));

    // 2-stage domain-warped fluid turbulence (silky billowing Northern Lights curtains)
    vec2 drift1 = windDir * (t * windSpeed);
    vec2 drift2 = vec2(windDir.x * 1.35, -windDir.y * 0.55) * (t * windSpeed * 0.85);
    vec2 q = vec2(
        fbm3(flowP * 1.85 - drift1 + vec2(0.0, 1.3)),
        fbm3(flowP * 1.85 - drift1 + vec2(4.7, 2.6))
    );
    float turb = fbm3(flowP * 2.05 + (q - 0.5) * 2.35 - drift2);

    // Smooth downwind wake advection using ONLY the silky potential field (zero ghost outlines!)
    vec2 advectUv = (windDir + (q - 0.5) * 0.65) * vec2(1.0 / max(aspect, 0.2), 1.0);
    vec4 up1 = texture(u_field, clamp(v_uv - advectUv * 0.055, vec2(0.0), vec2(1.0)));
    vec4 up2 = texture(u_field, clamp(v_uv - advectUv * 0.115, vec2(0.0), vec2(1.0)));
    float smoothWake = clamp((up1.a * 0.65 + up2.a * 0.45) * (1.0 - smoothPot * 0.65), 0.0, 1.0);
    float localEdgeCatch = edge * (0.45 + 0.55 * turb);

    // Sweeping Northern Lights curtain folds (broad luminous S-curves flowing left -> right!)
    float reliefShift = (depthMode > 0.5) ? (ch0 * 2.15) : (smoothPot * 1.05);
    float phase1 = dot(flowP, vec2(2.35, -1.45)) - t * 1.35 + (turb - 0.5) * 4.4 + (q.x - 0.5) * 2.2 - reliefShift;
    float phase2 = dot(flowP, vec2(1.85, 1.65)) - t * 0.95 - (turb - 0.5) * 3.4 + (q.y - 0.5) * 2.4 + reliefShift * 0.6;

    float ribbon1 = exp(-pow(sin(phase1) * 1.65, 2.0));
    float ribbon2 = exp(-pow(sin(phase2) * 1.95, 2.0)) * 0.72;
    float auroraWave = clamp(ribbon1 * 0.92 + ribbon2 * 0.65, 0.0, 1.25);

    float leftPulse = 0.78 + 0.35 * smoothstep(0.95, 0.0, v_uv.x) * (0.5 + 0.5 * sin(v_uv.y * 2.8 - t * 1.4 + turb * 3.2));

    float energy = 0.0;
    float dimAlpha = 0.0;
    float depthCoolMix = 0.0;

    if (depthMode < 0.5) {
        // ---- EEVEE / IMAGE EDITOR: TURBULENT AURORA FLOWING AROUND SOLID OBJECTS ----
        float objMask = ch0;
        float outside = 1.0 - objMask;

        float solidCore = objMask * smoothstep(0.20, 0.75, smoothPot);
        float rimKiss = objMask * (1.0 - solidCore) * edge * (0.12 + 0.55 * auroraWave);

        float outerCurtain = outside * auroraWave * leftPulse * 0.98;
        float outerCatch = outside * (localEdgeCatch * 0.82 + smoothWake * 0.95) * (0.16 + 1.10 * auroraWave);

        energy = outerCurtain + outerCatch * 0.76 + rimKiss * 0.42;

        dimAlpha = outside * (0.46 + (1.0 - auroraWave) * 0.14);
        dimAlpha = clamp(dimAlpha, 0.0, 0.58);
    } else {
        // ---- DEPTH / MIST: 3D VOLUMETRIC AURORA FLOWING AROUND NEAREST VOLUMES ----
        float closeness = ch0;
        float nearWeight = pow(closeness, 1.25);
        float upwindNear = clamp(up1.a * 0.65 + up2.a * 0.45, 0.0, 1.0);
        float heroBody = smoothstep(0.58, 0.88, closeness);
        float outsideHero = 1.0 - heroBody;

        float scanZ = 0.88 - 0.60 * (0.5 - 0.5 * cos(t * 0.95));
        float zSlice = exp(-pow((closeness - scanZ) * 4.6, 2.0)) * smoothstep(0.06, 0.30, closeness);

        vec3 n3d = normalize(vec3(grad * 11.0, 0.32));
        float slopeCatch = pow(clamp(1.0 - n3d.z, 0.0, 1.0), 1.45) * (0.35 + 0.65 * max(0.0, dot(n3d.xy, windDir)));

        float airPresence = outsideHero * (0.24 + 0.76 * max(smoothstep(0.08, 0.55, closeness), upwindNear * 0.85));
        float outerCurtain = auroraWave * leftPulse * airPresence;
        float edgePlume = (localEdgeCatch * (0.35 + 0.85 * nearWeight) + outsideHero * smoothWake * 0.75 + slopeCatch * 0.65)
            * (0.14 + 1.02 * auroraWave);
        float zPulse = zSlice * (0.35 + 0.55 * auroraWave) * mix(0.65, 0.28, heroBody);

        energy = outerCurtain + edgePlume * 0.58 + zPulse * 0.68;
        depthCoolMix = clamp(1.0 - max(closeness, upwindNear * 0.6), 0.0, 1.0);

        dimAlpha = mix(0.58, 0.04, smoothstep(0.12, 0.72, closeness));
        dimAlpha = clamp(dimAlpha + outsideHero * (1.0 - auroraWave) * 0.08, 0.02, 0.64);
    }

    energy = clamp(energy, 0.0, 1.38);

    // Fine rotated hexagonal RGB phosphor triad dot-matrix (native screen pixels)
    vec2 px = v_uv * rectSafe;
    vec2 rotPx = mat2(0.89879, -0.43837, 0.43837, 0.89879) * px;
    float pitch = clamp(min(rectSafe.x, rectSafe.y) / 112.0, 5.6, 8.2);
    vec2 g = rotPx / pitch;

    float colorPhase = phase1 * 0.48 + turb * 2.4 - depthCoolMix * 1.45;
    vec3 colR = vec3(1.00, 0.34, 0.28) * (0.72 + 0.42 * sin(colorPhase + 0.1)) * mix(1.0, 0.66, depthCoolMix * depthMode);
    vec3 colG = vec3(0.28, 0.96, 0.50) * (0.72 + 0.42 * sin(colorPhase + 2.1));
    vec3 colB = vec3(0.42, 0.50, 1.00) * (0.74 + 0.40 * sin(colorPhase + 4.1)) * mix(1.0, 1.24, depthCoolMix * depthMode);

    vec3 mistIndigo = vec3(0.38, 0.42, 0.74);
    vec3 mistRoseGold = vec3(0.82, 0.56, 0.38);
    vec3 mistEmerald = vec3(0.26, 0.68, 0.56);
    float mMix = 0.5 + 0.5 * sin(colorPhase * 0.85);
    vec3 auroraBody = mix(mistIndigo, mix(mistEmerald, mistRoseGold, 0.5 + 0.5 * cos(colorPhase * 0.65)), mMix);
    auroraBody = mix(auroraBody, mistIndigo * 0.9, depthCoolMix * depthMode * 0.55);

    vec2 edgeD = min(v_uv, 1.0 - v_uv);
    float vignette = smoothstep(0.0, 0.055, min(edgeD.x, edgeD.y));
    float frameVignette = 0.48 + 0.52 * vignette;

    // ---- NORMAL WAITING MODE (u_reveal < 0.0) ----
    if (u_reveal < -0.5) {
        float dotMask = smoothstep(0.06, 0.28, energy);
        float dotRadius = mix(0.055, 0.215, smoothstep(0.06, 1.05, energy));
        float dR = hexDot(g + vec2(0.0, 0.0), dotRadius);
        float dG = hexDot(g + vec2(0.5, 0.288675), dotRadius);
        float dB = hexDot(g + vec2(0.0, 0.577350), dotRadius);

        vec3 phosphorDots = (dR * colR + dG * colG + dB * colB) * dotMask * (0.42 + 0.88 * energy);
        vec3 underVeil = auroraBody * pow(clamp(energy * 0.86, 0.0, 1.0), 1.32) * 0.42;
        vec3 emissive = (phosphorDots * 0.96 + underVeil) * frameVignette;

        fragColor = vec4(clamp(emissive * fadeIn, 0.0, 1.0), clamp(dimAlpha * fadeIn, 0.0, 0.70));
        return;
    }

    // ---- TOP-TO-BOTTOM TURBULENT REVEAL WAVE MODE (u_reveal in [0.0, 1.0]) ----
    // Above waveFrontY: new AI image underneath is cleanly revealed!
    // Below waveFrontY: old pre-render image + waiting aurora smoothly wait to be unveiled.
    float rev = clamp(u_reveal, 0.0, 1.0);
    float prog = rev * rev * (3.0 - 2.0 * rev); // silky ease-in-out
    float baseSweepY = mix(1.18, -0.22, prog);

    // Organically curving Northern Lights wave front (undulates with turbulence & object contours)
    float waveCurve = 0.062 * sin(v_uv.x * 4.6 - t * 2.1 + (turb - 0.5) * 3.0)
                    + 0.044 * (turb - 0.5)
                    + 0.032 * (q.y - 0.5)
                    - 0.026 * smoothPot;
    float waveFrontY = baseSweepY + waveCurve;
    float signedY = v_uv.y - waveFrontY; // >0 = above wave (revealed AI result), <0 = below wave (old image)

    // Smooth curtain wipe mask: 1.0 below the descending wave, 0.0 above it
    float belowMask = 1.0 - smoothstep(-0.042, 0.052, signedY);

    // Dramatic luminous aurora wave crest sweeping across the transition front
    float frontCore = exp(-pow(signedY * 14.0, 2.0));
    float trailingTail = exp(-pow(max(signedY, 0.0) * 7.8, 2.0)) * smoothstep(-0.04, 0.03, signedY);
    float leadingGlow = exp(-pow(min(signedY, 0.0) * 10.0, 2.0)) * smoothstep(0.04, -0.03, signedY);
    float waveIO = smoothstep(0.0, 0.09, rev) * smoothstep(1.0, 0.85, rev);
    float revealCrest = (frontCore * 1.40 + trailingTail * 0.82 + leadingGlow * 0.45) * (0.68 + 0.52 * turb) * waveIO;

    // Combine waiting aurora below the wave + sweeping reveal wave crest right across the boundary
    float combinedEnergy = clamp(energy * belowMask + revealCrest * 1.15, 0.0, 1.55);
    float dotMask = smoothstep(0.06, 0.26, combinedEnergy);
    float dotRadius = mix(0.055, 0.218, smoothstep(0.06, 1.08, combinedEnergy));
    float dR = hexDot(g + vec2(0.0, 0.0), dotRadius);
    float dG = hexDot(g + vec2(0.5, 0.288675), dotRadius);
    float dB = hexDot(g + vec2(0.0, 0.577350), dotRadius);

    // Waiting aurora component (only below the descending wave)
    vec3 waitDots = (dR * colR + dG * colG + dB * colB) * smoothstep(0.06, 0.28, energy) * (0.42 + 0.88 * energy);
    vec3 waitVeil = auroraBody * pow(clamp(energy * 0.86, 0.0, 1.0), 1.32) * 0.42;
    vec3 waitEmissive = (waitDots * 0.96 + waitVeil) * frameVignette;

    // Old image underneath the waiting aurora (composited accurately below waveFrontY)
    vec4 beforeSample = texture(u_before, v_uv);
    vec3 beforeBase = mix(vec3(0.14), beforeSample.rgb, beforeSample.a);
    vec3 beforeWithAurora = clamp(beforeBase * (1.0 - dimAlpha) + waitEmissive, 0.0, 1.0);

    // Glowing Northern Lights sweep crest + crisp RGB phosphor sparks unveiling the new AI image
    vec3 crestWarm = vec3(1.00, 0.76, 0.24);
    vec3 crestIridescent = mix(auroraBody * 1.25, crestWarm, 0.38 + 0.35 * sin(v_uv.x * 5.0 + colorPhase));
    vec3 crestDots = (dR * colR + dG * colG + dB * colB) * dotMask * revealCrest * 0.78;
    vec3 crestRibbon = crestIridescent * pow(clamp(revealCrest * 0.78, 0.0, 1.0), 1.32) * 0.34;
    vec3 sweepGlow = (crestDots + crestRibbon) * (0.72 + 0.28 * vignette);

    // Premultiplied alpha output:
    //   belowMask = 1 -> shows 100% beforeWithAurora (hides new image underneath until wave arrives)
    //   belowMask = 0 -> alpha = 0 -> shows 100% crisp new AI image + fading trailing sweepGlow!
    vec3 outRgb = beforeWithAurora * belowMask + sweepGlow;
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


def _load_rgba_array_blender_main_thread(image_path: str, max_dim: int = _FIELD_MAX_DIM):
    """Load an image into a bottom-to-top (h, w, 4) float32 sRGB array scaled to <= max_dim.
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
    """Fast pure-NumPy strided/bilinear downsample of (H, W, 4) to <= _FIELD_MAX_DIM."""
    import numpy as np

    h, w, _ = rgba_hi.shape
    if max(h, w) <= _FIELD_MAX_DIM:
        return rgba_hi
    scale = float(_FIELD_MAX_DIM) / float(max(h, w))
    out_w = max(32, int(round(w * scale)))
    out_h = max(32, int(round(h * scale)))
    chans = [_bilinear_resize_2d(rgba_hi[:, :, c], out_h, out_w) for c in range(4)]
    return np.stack(chans, axis=2)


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

    edge_norm = np.clip(grad_mag / max(0.15, float(np.percentile(grad_mag, 95))), 0.0, 1.0)
    salience = _smooth_blur(edge_norm, radius=max(4, min(rgb.shape[0], rgb.shape[1]) // 28), passes=2)
    sal_hi = max(0.25, float(np.percentile(salience, 82)))
    return np.clip((salience / sal_hi - 0.35) * 1.8, 0.0, 1.0)


def _compute_depth_field_from_rgba(arr) -> Optional[tuple[int, int, object]]:
    """Build (w, h, contiguous_float32_rgba) 3D depth-volumetric field from a Mist depth image."""
    import numpy as np

    h, w, _ = arr.shape
    rgb = np.clip(arr[:, :, :3], 0.0, 1.0)
    lum = 0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2]

    d_far = float(np.percentile(lum, 98.5))
    d_near = float(np.percentile(lum, 1.5))
    span = max(d_far - d_near, 0.06)
    closeness = np.clip((d_far - lum) / span, 0.0, 1.0).astype(np.float32)

    depth_grad = _compute_sobel_edges(closeness)
    grad_hi = max(0.16, float(np.percentile(depth_grad, 97)))
    edge = np.clip((depth_grad / grad_hi) * (0.25 + 0.85 * closeness), 0.0, 1.0).astype(np.float32)

    fg_pixels = closeness[closeness > 0.14]
    if fg_pixels.size > 64:
        hero_thresh = max(0.45, min(0.75, float(np.percentile(fg_pixels, 42))))
    else:
        hero_thresh = 0.50
    hero_mask = np.clip((closeness - (hero_thresh - 0.12)) / 0.24, 0.0, 1.0).astype(np.float32)

    dist_out = _compute_dist_out_fast(hero_mask, h, w, radius_fraction=0.28)

    r_pot = max(5, int(round(min(w, h) * 0.036)))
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

    mask_p = np.pad(obj_mask, 1, mode="edge")
    mgx = mask_p[1:-1, 2:] - mask_p[1:-1, :-2]
    mgy = mask_p[2:, 1:-1] - mask_p[:-2, 1:-1]
    sil_edge = np.clip(np.sqrt(mgx * mgx + mgy * mgy) * 2.2, 0.0, 1.0)
    inner_edge = np.clip(grad_mag * 1.85, 0.0, 1.0) * (0.15 + 0.85 * obj_mask)
    edge = np.clip(np.maximum(sil_edge, inner_edge * 0.65), 0.0, 1.0)

    dist_out = _compute_dist_out_fast(obj_mask, h, w, radius_fraction=0.30)

    r_pot = max(9, int(round(min(w, h) * 0.062)))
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
    info.push_constant("FLOAT", "u_reveal")
    info.push_constant("VEC2", "u_rect_size")
    info.push_constant("VEC2", "u_field_texel")
    info.sampler(0, "FLOAT_2D", "u_field")
    info.sampler(1, "FLOAT_2D", "u_before")
    info.fragment_out(0, "VEC4", "fragColor")
    info.vertex_source(_VERTEX_SOURCE)
    info.fragment_source(_FRAGMENT_SOURCE)

    shader = gpu.shader.create_from_info(info)
    _state["shader"] = shader
    return shader


def _ensure_textures():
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
        tex, before_tex = _ensure_textures()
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
        if reveal_val >= 0.0 and before_tex is None:
            return

        gpu.state.blend_set("ALPHA_PREMULT")
        shader.bind()
        shader.uniform_float("u_mvp", mvp)
        shader.uniform_float("u_time", float(time.perf_counter() - _state["start_time"]))
        shader.uniform_float("u_is_depth", 1.0 if _state["is_depth"] else 0.0)
        shader.uniform_float("u_reveal", reveal_val)
        shader.uniform_float("u_rect_size", (rect_w, rect_h))
        shader.uniform_float("u_field_texel", (1.0 / max(1.0, float(tw)), 1.0 / max(1.0, float(th))))
        shader.uniform_sampler("u_field", tex)
        shader.uniform_sampler("u_before", before_tex if before_tex is not None else tex)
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
    field,
    before_payload,
    is_depth: bool = False,
    target_image_names: Optional[set[str]] = None,
    match_render_result: bool = True,
) -> None:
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
        before_f32 = np.ascontiguousarray(np.clip(rgba_hi, 0.0, 1.0).ravel(), dtype=np.float32)

        rgba_field = _downsample_rgba_for_field(rgba_hi)
        field = _compute_field_from_rgba(rgba_field, is_depth=is_depth)
        if field is None:
            return

        _activate_on_main_thread(
            field,
            (bw, bh, before_f32),
            is_depth=is_depth,
            target_image_names=target_image_names,
            match_render_result=match_render_result,
        )
    except Exception as exc:
        print(f"[NANO BANANA] Could not start GPU render overlay: {exc}")


def hold_before_frame() -> None:
    """Seamlessly pin the before-image + aurora on top while swapping the underlying image datablock."""
    if not _state["active"]:
        return
    _state["hold_start_time"] = time.perf_counter()
    _state["reveal_mode"] = 1


def trigger_reveal_transition(
    target_image_names: Optional[set[str]] = None,
    match_render_result: bool = False,
) -> None:
    """Launch the smooth top-to-bottom turbulent Northern Lights reveal wave over the new AI image."""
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
    _deactivate_now_main_thread()
