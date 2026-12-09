<div align="center">

# Nanode AI Render Engine

**Nano Banana 3 (`8K` + Native RGBA Alpha) & Gemini Omni 1.2 Flash — natively inside Blender**

[Website](https://nanode.tech) |
[Documentation](https://nanode.tech/docs/#installation) |
[Download](https://github.com/Kovname/nano-banana-render/releases) |
[Pricing](https://nanode.tech/pricing) |
[Issues](https://github.com/Kovname/nano-banana-render/issues)

[![Version](https://img.shields.io/badge/version-2.9.0-ffc400?style=flat-square)](https://github.com/Kovname/nano-banana-render/releases)
[![Nano Banana 3](https://img.shields.io/badge/Nano%20Banana%203-8K%20%2B%20RGBA%20Alpha-ffc400?style=flat-square)](https://nanode.tech/docs/#image-rendering)
[![Gemini Omni 1.2](https://img.shields.io/badge/Gemini%20Omni-1.2%20Flash-4285f4?style=flat-square&logo=google&logoColor=white)](https://nanode.tech/docs/#omni-engine)
[![Blender](https://img.shields.io/badge/Blender-4.5%20%7C%205.0-f5792a?style=flat-square&logo=blender&logoColor=white)](https://www.blender.org/)
[![License](https://img.shields.io/badge/license-GPL--3.0-2ea44f?style=flat-square)](LICENSE)
[![Quality Gate](https://sonarcloud.io/api/project_badges/measure?project=Kovname_nano-banana-render&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=Kovname_nano-banana-render)

</div>

> **Nano Banana 3 is now in Nanode!**
> Version **2.9.0** brings Google's flagship **`gemini-nano-banana-3`** directly into Blender with **native transparent PNG alpha**, **8K output**, **direct AI upscaling**, and **one-click background removal** — alongside **`gemini-omni-1.2-flash`** as the single unified video engine.

Nanode turns Blender blockouts, Eevee renders, animation guides, and reference images into finished AI-assisted images and videos. It runs as native Blender render engines and editor panels, so generated renders, RGBA cutouts, textures, and video strips stay right inside your scene, Render History, Image Editor, and Video Sequencer.

---

## What's New in 2.9 — Nano Banana 3 & Omni 1.2

- **Nano Banana 3 (`gemini-nano-banana-3`) is live and set as default** across Nano Banana Render Engine, Nanode AI Editor, and AI Texturing.
- **Native Alpha Transparency (RGBA PNG)** — render 3D objects onto true transparent backgrounds directly from Blender. Choose `Background: Transparent (RGBA)` in Render Mode or Image Editor (or simply enable Blender's native `Film > Transparent` in Eevee mode). Alpha is preserved end-to-end across viewport capture, F12 Render Result, packed Blender images, and Render History.
- **8K Cinema Resolution (`8192px`)** — Nano Banana 3 unlocks `1K`, `2K`, `4K`, and **`8K`** output directly from your Blender camera aspect ratio.
- **One-Click Direct Upscale (`2K / 4K / 8K`)** — iterate fast and cheap at `1K`, then click **Direct Upscale** in Nanode AI Editor to upsample with Nano Banana 3's native `UPSCALE` task while preserving exact composition, lighting, alpha, and aspect ratio.
- **One-Click Subject Cutout (`Remove Background (Alpha)`)** — segment any render or photo in Blender's Image Editor onto a clean transparent RGBA background with crisp edges.
- **Unified Video Engine: Gemini Omni 1.2 Flash (`gemini-omni-1.2-flash`)** — replaces all legacy video models (Veo and older Omni previews) with a single current model across Omni Engine, AI Video Director, and AI Video Editor (`720p`, `4s / 6s / 8s / 10s`, `16:9` & `9:16`, with synchronized audio).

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

## Video Examples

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

## Image Examples

### Depth to render

| Depth input | Result |
| :---: | :---: |
| <img src="docs/images/depth_input.png" alt="Depth input" height="300"> | <img src="docs/images/depth_result.png" alt="Generated render" height="300"> |

### Eevee enhancement

| Eevee draft | Result |
| :---: | :---: |
| <img src="docs/images/reg_render.png" alt="Eevee draft" height="300"> | <img src="docs/images/reg_prompt_result.png" alt="Enhanced result" height="300"> |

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
- Video credits are reserved once per unique request and automatically refunded on API or safety failure.
- **Personal Google API Key mode** (`AQ...` and `AIza...`) bypasses Nanode credits completely.

Current credit packages are listed at [nanode.tech/pricing](https://nanode.tech/pricing).

## Supported by Google Cloud for Startups

<p align="center">
  <img src="https://upload.wikimedia.org/wikipedia/commons/5/51/Google_Cloud_logo.svg" width="200" alt="Google Cloud">
</p>

Nanode is supported by the **Google Cloud for Startups** program. Its cloud credits help us operate the AI infrastructure behind Nanode and continue developing the open-source Blender add-on. Thank you to Google Cloud for supporting independent creators and open-source tools.

## Feedback and Support

- [Open a GitHub issue](https://github.com/Kovname/nano-banana-render/issues)
- Use the in-addon feedback controls
- Email [contact@nanode.tech](mailto:contact@nanode.tech)

## License

Nanode AI Render Engine is open-source software licensed under [GPL-3.0](LICENSE). Google model availability, regional restrictions, pricing, and API behavior are controlled by Google and can change over time.

<div align="center">

Built by [Kovname](https://github.com/Kovname)

[Star](https://github.com/Kovname/nano-banana-render) |
[Download](https://github.com/Kovname/nano-banana-render/releases) |
[Website](https://nanode.tech)

</div>
