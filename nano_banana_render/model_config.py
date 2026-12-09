IMAGE_MODEL_ITEMS = [
    ("NANO_BANANA_3", "Nano Banana 3", "gemini-nano-banana-3 - latest flagship, up to 8K, native RGBA alpha & direct upscale"),
    ("NANO_BANANA_2_1", "Nano Banana 2.1", "gemini-nano-banana-2.1 - fast, balanced quality (up to 4K)"),
    ("NANO_BANANA_2_LITE", "Nano Banana 2 Lite", "gemini-3.1-flash-lite-image - fastest, 1K only"),
    ("NANO_BANANA_2", "Nano Banana 2", "gemini-3.1-flash-image - fast, balanced quality (up to 4K)"),
    ("NANO_BANANA_PRO", "Nano Banana Pro", "gemini-3-pro-image - high quality (up to 4K)"),
    ("NANO_BANANA", "Nano Banana", "gemini-2.5-flash-image - legacy 1K"),
]

MODEL_MAP = {
    "NANO_BANANA_3": "gemini-nano-banana-3",
    "NANO_BANANA_2_1": "gemini-nano-banana-2.1",
    "NANO_BANANA_2_LITE": "gemini-3.1-flash-lite-image",
    "NANO_BANANA_2": "gemini-3.1-flash-image",
    "NANO_BANANA_PRO": "gemini-3-pro-image",
    "NANO_BANANA": "gemini-2.5-flash-image",
    "gemini-nano-banana-3": "gemini-nano-banana-3",
    "gemini-nano-banana-2.1": "gemini-nano-banana-2.1",
}

IMAGE_COSTS = {
    "NANO_BANANA_3": {"1024": 10, "2048": 15, "4096": 60, "8192": 120, "AUTO": 10},
    "gemini-nano-banana-3": {"1024": 10, "2048": 15, "4096": 60, "8192": 120, "AUTO": 10},
    "NANO_BANANA_2_1": {"1024": 10, "2048": 15, "4096": 60, "8192": None, "AUTO": 10},
    "gemini-nano-banana-2.1": {"1024": 10, "2048": 15, "4096": 60, "8192": None, "AUTO": 10},
    "NANO_BANANA_2_LITE": {"1024": 5, "2048": None, "4096": None, "8192": None, "AUTO": 5},
    "NANO_BANANA_2": {"1024": 10, "2048": 15, "4096": 60, "8192": None, "AUTO": 10},
    "NANO_BANANA_PRO": {"1024": 30, "2048": 45, "4096": 60, "8192": None, "AUTO": 30},
    "NANO_BANANA": {"1024": 10, "2048": None, "4096": None, "8192": None, "AUTO": 10},
}

IMAGE_BACKGROUND_ITEMS = [
    ("AUTO", "Auto", "Let the model decide background transparency (preserves RGBA when appropriate)"),
    ("OPAQUE", "Opaque", "Generate a solid opaque background"),
    ("TRANSPARENT", "Transparent (RGBA)", "Native alpha-transparent PNG background (Nano Banana 3)"),
]

ALPHA_SUPPORTED_MODELS = {
    "NANO_BANANA_3",
    "gemini-nano-banana-3",
}

UPSCALE_SUPPORTED_MODELS = {
    "NANO_BANANA_3",
    "gemini-nano-banana-3",
}

OMNI_TASK_ITEMS = [
    ("auto", "Auto Director", "Choose the best Omni video task from the current context"),
    ("image_to_video", "Animate Current Frame", "Animate the current render or viewport frame"),
    ("reference_to_video", "Reference Motion", "Use references to guide motion and style"),
    ("edit", "Edit Last Clip", "Iteratively edit the latest Omni clip"),
]

VIDEO_DURATION_ITEMS = [
    ("4", "4s", "Short motion test"),
    ("6", "6s", "Balanced video length"),
    ("8", "8s", "Longest supported clip"),
]

OMNI_DURATION_ITEMS = [
    ("4", "4s", "Short motion test"),
    ("6", "6s", "Balanced video length"),
    ("8", "8s", "Longer video"),
    ("10", "10s", "Maximum Gemini Omni Flash output length"),
]

VIDEO_EDIT_DURATION_ITEMS = [
    ("AUTO", "Auto", "Match the source video duration"),
    *OMNI_DURATION_ITEMS,
]

DEFAULT_VIDEO_MODEL = "gemini-omni-1.2-flash"

OMNI_MODELS = {
    "gemini-omni-1.2-flash",
}

LEGACY_OMNI_MODELS = {
    "gemini-omni-1.1-flash",
    "gemini-omni-flash-preview",
}

VIDEO_MODEL_ITEMS = [
    ("gemini-omni-1.2-flash", "Gemini Omni 1.2 Flash", "Latest Gemini Omni 720p video generation and editing"),
]

VIDEO_DIRECTOR_TASK_ITEMS = [
    ("auto", "Auto Director", "Let Omni choose the best generation workflow", 0),
    ("text_to_video", "Text to Video", "Generate a shot from a text prompt", 1),
    ("image_to_video", "Image to Video", "Animate a selected first frame", 2),
    ("first_last", "First / Last Frames", "Generate motion between two selected frames", 3),
    ("reference_to_video", "Reference Images", "Guide the subject with reference images", 4),
    ("edit", "Edit Video", "Transform an existing video while preserving its motion", 5),
]

VIDEO_RESOLUTION_ITEMS = [
    ("720p", "720p", "Fastest and cheapest", 0),
]

VIDEO_ASPECT_ITEMS = [
    ("16:9", "16:9", "Landscape"),
    ("9:16", "9:16", "Vertical"),
]

OMNI_CREDITS_PER_SECOND = {
    "auto": 20,
    "text_to_video": 20,
    "image_to_video": 20,
    "reference_to_video": 22,
    "edit": 24,
}


def get_model_name(model_key: str) -> str:
    return MODEL_MAP.get(model_key, MODEL_MAP["NANO_BANANA_3"])


def get_image_cost(model_key: str, resolution: str) -> int | None:
    return IMAGE_COSTS.get(model_key, IMAGE_COSTS["NANO_BANANA_PRO"]).get(str(resolution), 30)


def supports_image_resolution(model_key: str, resolution: str) -> bool:
    return get_image_cost(model_key, resolution) is not None


def get_max_image_resolution_label(model_key: str) -> str:
    costs = IMAGE_COSTS.get(model_key, {})
    if costs.get("8192") is not None:
        return "8K"
    if costs.get("4096") is not None:
        return "4K"
    if costs.get("2048") is not None:
        return "2K"
    return "1K"


def get_unsupported_resolution_message(model_key: str) -> str:
    max_label = get_max_image_resolution_label(model_key)
    if max_label == "1K":
        return "Selected model supports 1K only"
    return f"Selected model supports up to {max_label} (use Nano Banana 3 for 8K)"


def supports_native_alpha(model_key: str) -> bool:
    return model_key in ALPHA_SUPPORTED_MODELS


def supports_direct_upscale(model_key: str) -> bool:
    return model_key in UPSCALE_SUPPORTED_MODELS


def normalize_background_mode(value: str | None) -> str | None:
    normalized = (value or "").strip().lower()
    if normalized in {"auto", "opaque", "transparent"}:
        return normalized
    return None


def get_omni_cost(task: str, duration: str | int) -> int:
    duration_int = int(duration)
    return OMNI_CREDITS_PER_SECOND.get(task, OMNI_CREDITS_PER_SECOND["auto"]) * duration_int


def is_omni_model(model: str) -> bool:
    return model in OMNI_MODELS


def is_omni_history_model(model: str) -> bool:
    return model in OMNI_MODELS or model in LEGACY_OMNI_MODELS


def get_video_cost(model: str, task: str, resolution: str, duration: str | int) -> int | None:
    if not is_omni_model(model):
        return None
    if resolution != "720p":
        return None
    omni_task = task if task in OMNI_CREDITS_PER_SECOND else "auto"
    return get_omni_cost(omni_task, duration)
