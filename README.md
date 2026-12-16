<div align="center">

# Nanode AI Render Engine

**Nano Banana 3 (`8K` + Native RGBA Alpha) & Gemini Omni 1.2 Flash — natively inside Blender**

[Website](https://nanode.tech) |
[Documentation](https://nanode.tech/docs/#installation) |
[Download](https://github.com/Kovname/nano-banana-render/releases) |
[Pricing](https://nanode.tech/pricing) |
[Discussions](https://github.com/Kovname/nano-banana-render/discussions) |
[Issues](https://github.com/Kovname/nano-banana-render/issues)

[![Version](https://img.shields.io/badge/version-2.9.6-ffc400?style=flat-square)](https://github.com/Kovname/nano-banana-render/releases)
[![Nano Banana 3](https://img.shields.io/badge/Nano%20Banana%203-8K%20%2B%20RGBA%20Alpha-ffc400?style=flat-square)](https://nanode.tech/docs/#image-rendering)
[![Gemini Omni 1.2](https://img.shields.io/badge/Gemini%20Omni-1.2%20Flash-4285f4?style=flat-square&logo=google&logoColor=white)](https://nanode.tech/docs/#omni-engine)
[![Blender](https://img.shields.io/badge/Blender-4.5%20%E2%80%93%205.2-f5792a?style=flat-square&logo=blender&logoColor=white)](https://www.blender.org/)
[![License](https://img.shields.io/badge/license-GPL--3.0-2ea44f?style=flat-square)](LICENSE)
[![Quality Gate](https://sonarcloud.io/api/project_badges/measure?project=Kovname_nano-banana-render&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=Kovname_nano-banana-render)

</div>

> **Nanode v2.9.6 is live (Minor Auth & Privacy Update for v2.9)!**
> Upgrades Google sign-in to **zero-localhost server polling** (works across all browsers & OSes), makes server-side render storage **strictly opt-in (Private by default)** with 2-way web/Blender sync, adds an optional **Report Render Issue** button, and builds on all **v2.9 / v2.9.5** features — including **Nano Banana 3 (`8K` + native RGBA alpha)**, **Gemini Omni 1.2 Flash**, **60 FPS GPU render & reveal effect**, **1:1 OCIO color matching**, and **Blender 4.5–5.2 Extension support**.

Nanode turns Blender blockouts, Mist depth maps, Eevee renders, hand-painted lighting masks, and animation guides into finished AI-assisted images and videos. It runs as native Blender render engines and editor panels, so generated renders, RGBA cutouts, textures, and video strips stay right inside your scene, Render History, Image Editor, and Video Sequencer.

---

## Full Render Cycle Showcase (v2.9.5)

Live captures of Nanode's real-time 60 FPS GPU shader & top-to-bottom reveal wave turning raw Blender passes into final renders. Click any animation to open the full-resolution MP4 video.

<table>
  <tr>
    <th width="33%">1. Mist Depth → Photoreal Cinema</th>
    <th width="33%">2. Image Editor Mask Relight</th>
    <th width="33%">3. Eevee Draft → Commercial Shot</th>
  </tr>
  <tr>
    <td><a href="docs/videos/demo-depth.mp4"><img src="docs/videos/demo-depth.webp" alt="Mist depth map transforming into photoreal medieval battle render"></a></td>
    <td><a href="docs/videos/demo-inpaint.mp4"><img src="docs/videos/demo-inpaint.webp" alt="Painted red and blue lighting guide transforming into dramatic studio render"></a></td>
    <td><a href="docs/videos/demo-eevee.mp4"><img src="docs/videos/demo-eevee.webp" alt="Raw Eevee product draft transforming into sunlit photoreal studio render"></a></td>
  </tr>
  <tr>
    <td>3D depth-aware GPU aurora wraps around foreground geometry and sweeps away to unveil the finished cinema render.</td>
    <td>Rough red &amp; blue lighting strokes painted directly in Blender's Image Editor become volumetric studio spotlights.</td>
    <td>Flat Eevee viewport product shot flows seamlessly into sunlit botanical lighting while keeping every capsule locked.</td>
  </tr>
</table>

---

## What's New in 2.9.6 (Minor Privacy & Auth Update)

- **Zero-Localhost Web Authentication**: replaced local `localhost` HTTP callbacks with one-time server session polling so Google login works reliably in Chrome, Firefox, Brave, and Safari on Windows, macOS, and Linux without browser Private Network Access or firewall blocks.
- **Strict Opt-In Render Storage (Private by Default)**: server-side render storage is now OFF by default (`Private` mode) with a clear cloud-processing disclaimer, synchronized 2-way between Blender Add-on Preferences and your account on `nanode.tech/pricing`.
- **Voluntary "Report Render Issue" Button**: subtle utility button at the bottom of the Nanode panel lets you explicitly share a single problematic render with a note for troubleshooting.

---

## What's New in 2.9.5

### Real-Time 60 FPS GPU Render Effect & Smooth Reveal (Optional)
- **Turbulent Northern Lights GPU Shader**: runs natively on Blender's GPU (`OpenGL / Vulkan / Metal`) at 60 FPS (<0.12 ms/frame, ~0% CPU wait load) across both the **F12 Render Window** and **Image Editor** (Inpaint, Smart Points, Upscale, Remove Background, Style Transfer).
- **Contour-Aware & 3D Depth-Aware**: flows organically around solid 3D silhouettes without obscuring your model in Eevee/Editor mode, and reacts to true 3D camera proximity, occlusion edges, and relief in **Depth Map (Mist)** mode.
- **Top-to-Bottom Reveal Transition**: when AI finishes, a glowing turbulent wave glides smoothly from top to bottom to unveil the finished result with zero flicker.
- **Easy Toggle in Preferences**: don't want the animation or prefer minimal GPU usage? Disable **Render Preview Animation (60 FPS GPU)** anytime in `Edit → Preferences → Add-ons → Nanode AI Render Engine → Interface & Performance`.

### Viewport, Color Management & UX Fixes
- **1:1 OCIO Color Matching in `Render Result`**: uses Blender's built-in `PyOpenColorIO` inverse Display/View transform (`AgX`, `Filmic`, `Standard`, plus active `Look`, `Exposure`, and `Gamma`) so `Render Result` matches `Nano Banana Render` and saved PNGs with zero contrast washout.
- **Auto-Maximized Render Window & Zero-Jump Swap**: F12 automatically opens the Render Window maximized, fits the full frame cleanly in view, displays a single native Blender render timer, and swaps `Render Result` to 2K/4K/8K AI outputs in the exact same screen rectangle with zero zoom jump.
- **Blender 4.5–5.2 Extension Ready**: full compatibility with Blender's native Extension system (`blender_manifest.toml`), package-safe preference lookups, and clean add-on reloads.

### Backend, Security & Stability Upgrades
- **Hardened Cloud Backend**: upgraded server infrastructure with signed media access, atomic credit reservation & automatic failure refunds, tightened OAuth & webhook verification, brute-force protection, pinned SHA-256 locked dependencies, and faster cached asset pipelines.
- **Bug Fixes & Code Quality**: fixed zip-slip updater edge cases, Blender 5.2 context-override errors on temporary render screens, double-gamma washout, and cleaned static analysis issues across the codebase (**SonarCloud Quality Gate: Passed**, `0` Security & `0` Reliability issues).

---

## Core Capabilities (2.9.x — Nano Banana 3 & Omni 1.2)

- **Nano Banana 3 (`gemini-nano-banana-3`) is default** across Nano Banana Render Engine, Nanode AI Editor, and AI Texturing.
- **Native Alpha Transparency (RGBA PNG)** — render 3D objects onto true transparent backgrounds directly from Blender (`Background: Transparent (RGBA)` or Blender's native `Film > Transparent` in Eevee mode). Alpha is preserved end-to-end across viewport capture, F12 Render Result, packed Blender images, and Render History.
- **8K Cinema Resolution (`8192px`)** — supports `1K`, `2K`, `4K`, and **`8K`** output directly from your Blender camera aspect ratio.
- **One-Click Direct Upscale (`2K / 4K / 8K`)** — iterate fast at `1K`, then upsample natively with Nano Banana 3's `UPSCALE` task while preserving composition, lighting, alpha, and aspect ratio.
- **One-Click Subject Cutout (`Remove Background (Alpha)`)** — segment any render or photo in Blender's Image Editor onto a clean transparent RGBA background.
- **Unified Video Engine: Gemini Omni 1.2 Flash (`gemini-omni-1.2-flash`)** — camera-guided `720p` video generation (`4s / 6s / 8s / 10s`, `16:9` & `9:16`, with synchronized audio) across Omni Engine, AI Video Director, and AI Video Editor.

---

## Supported Models

### Image Generation

| Nanode name | Google model | Output | Highlights | Nanode credits |
| --- | --- | --- | --- | ---: |
| **Nano Banana 3** | `gemini-nano-banana-3` | `1K / 2K / 4K / 8K` | Flagship, native RGBA alpha, direct upscale & cutout | `10 / 15 / 60 / 120` |
| Nano Banana 2.1 | `gemini-nano-banana-2.1` | `1K / 2K / 4K` | Fast, balanced production rendering | `10 / 15 / 60` |
| Nano Banana 2 Lite | `gemini-3.1-flash-lite-image` | `1K` | Fastest low-cost drafts | `5` |
| Nano Banana 2 | `gemini-3.1-flash-image` | `1K / 2K / 4K` | Balanced production rendering and editing | `10 / 15 / 60` |
| Nano Banana Pro | `gemini-3-pro-image` | `1K / 2K / 4K` | High-detail studio rendering | `30 / 45 / 60` |
| Nano Banana | `gemini-2.5-flash-image` | `1K` | Legacy-compatible workflow | `10` |

### Video Generation

| Nanode name | Google model | Output | Workflows |
| --- | --- | --- | --- |
| **Gemini Omni 1.2 Flash** | `gemini-omni-1.2-flash` | `720p` (`4s–10s`, `16:9` / `9:16`) | Omni Engine animation rendering, text/image/reference-to-video, AI video editing, style transfer & audio |

---

## Video Examples (Omni 1.2 Flash)

Click a preview to open the full video.

<table>
  <tr>
    <th width="33%">1. Eevee Motion Guide</th>
    <th width="33%">2. Omni Render</th>
    <th width="33%">3. Omni + Style Reference</th>
  </tr>
  <tr>
    <td><a href="docs/videos/1.mp4"><img src="docs/videos/omni-eevee-motion-guide.gif" alt="Eevee motion guide animation"></a></td>
    <td><a href="docs/videos/2.mp4"><img src="docs/videos/omni-render.gif" alt="Omni render animation"></a></td>
    <td><a href="docs/videos/3.mp4"><img src="docs/videos/omni-style-reference.gif" alt="Omni style reference animation"></a></td>
  </tr>
  <tr>
    <td>Original camera, animation, timing, and scene layout rendered with Eevee.</td>
    <td>Finished materials, lighting, shading, reflections, atmosphere, and color grade.</td>
    <td>The same motion and subject identity rendered in the visual language of a reference image.</td>
  </tr>
</table>

---

## Blender Workflows

### Nano Banana Render Engine

- Convert Depth/Mist passes into finished renders while locking camera and 3D geometry.
- Enhance Eevee renders with photorealistic materials, lighting, texture detail, and atmosphere.
- Generate **`1K`, `2K`, `4K`, or `8K`** output depending on the selected model.
- Render directly with **Native Transparent Background (RGBA PNG)** using Nano Banana 3 (automatically respects Blender's `Film > Transparent` when `Background` is set to `Auto`).
- Apply style references without copying subjects or composition.
- Browse visual Render History and restore exact packed RGBA renders.

### Nanode AI Editor (Image Editor)

- Perform full-frame edits, mask-based inpainting, and **Smart Points** localized edits directly in Blender.
- **Remove Background (Alpha)**: one-click subject segmentation onto a transparent RGBA canvas (Nano Banana 3).
- **Direct Upscale (`2K / 4K / 8K`)**: native high-res upsampling that preserves composition, details, and alpha (Nano Banana 3).
- Control output background (`Auto`, `Opaque`, or `Transparent (RGBA)`) for alpha-preserving edits.
- Add reference objects with matched lighting, shadows, and color grading.

### Omni Engine (`Gemini Omni 1.2 Flash`)

- Capture the active Blender animation using Eevee or Workbench.
- Upload the motion guide as a single clip in `16:9` or `9:16`.
- Re-render camera motion, timing, poses, and scene structure into a finished 720p video with synchronized audio.
- Add an optional style reference for materials, lighting, palette, and final grade.
- Load completed video and audio strips directly into your scene's Video Sequencer and reuse source guides from Video History.

### Nanode Video & AI Video Editor (`Gemini Omni 1.2 Flash`)

Available in the Video Sequencer sidebar under `Nanode Video`.

- Generate from text, an image, or up to 3 reference images — or edit any Movie Strip / local clip while preserving motion and timing.
- Select frames directly from Render History or use **Continue from Playhead** on any visible Sequencer frame.
- Automatic source-duration matching, optional strict visual style references, live job queue, and automatic refunds on API/safety failures.

### Nanode AI Texturing

- Project context-aware PBR/stylized textures onto 3D meshes from multi-angle orthographic cameras.
- Supports **Nano Banana 3** and optional style reference images.

---

## Documentation

<div align="center">

Installation, authentication, Nano Banana 3 alpha & 8K workflows, Omni 1.2 video pipelines, and troubleshooting are maintained in the Nanode documentation.

[![Open Nanode Documentation](https://img.shields.io/badge/Open_Nanode_Documentation-Installation_and_Workflows-ffc400?style=for-the-badge&labelColor=171717)](https://nanode.tech/docs/#installation)

**[Read the documentation](https://nanode.tech/docs/#installation)**

</div>

---

## More Image Examples

### Style-guided image rendering

| Eevee draft | Style reference | Result |
| :---: | :---: | :---: |
| <img src="docs/images/reg_render_2.png" alt="Eevee draft" height="260"> | <img src="docs/images/style_ref_2.png" alt="Style reference" height="260"> | <img src="docs/images/reg_prompt_result_2.png" alt="Style-guided result" height="260"> |

### AI texturing

| Plain object | Textured result |
| :---: | :---: |
| <img src="docs/images/texture_input.gif" alt="Plain object" height="300"> | <img src="docs/images/texture_result.gif" alt="AI-textured result" height="300"> |

### Smart Points

| Target points | Instructions | Result |
| :---: | :---: | :---: |
| <img src="docs/images/smart_points_input.png" alt="Smart Points input" height="260"> | <img src="docs/images/smart_points_prompt.png" alt="Smart Points instructions" height="260"> | <img src="docs/images/smart_points_result.png" alt="Smart Points result" height="260"> |

---

## Credits and Reliability

- New Nanode accounts receive **100 starter credits** after Google login.
- Exact credit cost is displayed before every image, upscale, cutout, and video job.
- Credits are reserved atomically per unique request and automatically refunded on API or safety failure.
- **Personal Google API Key mode (BYOK)** (`AQ...` and `AIza...`) bypasses Nanode credits completely.

Current credit packages are listed at [nanode.tech/pricing](https://nanode.tech/pricing).

## Supported by Google Cloud for Startups

<p align="center">
  <img src="https://upload.wikimedia.org/wikipedia/commons/5/51/Google_Cloud_logo.svg" width="200" alt="Google Cloud">
</p>

Nanode is supported by the **Google Cloud for Startups** program. Its cloud credits help us operate the AI infrastructure behind Nanode and continue developing the open-source Blender add-on. Thank you to Google Cloud for supporting independent creators and open-source tools.

## Feedback and Support

- [Join GitHub Discussions](https://github.com/Kovname/nano-banana-render/discussions)
- [Open a GitHub issue](https://github.com/Kovname/nano-banana-render/issues)
- Use the in-addon feedback controls
- Email [contact@nanode.tech](mailto:contact@nanode.tech)

## License

Nanode AI Render Engine is open-source software licensed under [GPL-3.0](LICENSE). Google model availability, regional restrictions, pricing, and API behavior are controlled by Google and can change over time.

<div align="center">

Built by [Vladyslav Kutsyi (Kovname)](https://github.com/Kovname)

[Star](https://github.com/Kovname/nano-banana-render) |
[Download](https://github.com/Kovname/nano-banana-render/releases) |
[Website](https://nanode.tech)

</div>
