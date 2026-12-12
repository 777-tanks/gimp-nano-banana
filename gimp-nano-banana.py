#!/usr/bin/env python3

import threading
import time
import base64
import hashlib
import math
import os
import sys
import json
import urllib.error
import urllib.request
import tempfile
import textwrap
import gi

gi.require_version('Gimp', '3.0')
gi.require_version('GimpUi', '3.0')
gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
gi.require_version('GdkPixbuf', '2.0')
gi.require_version('Pango', '1.0')

from gi.repository import Gimp, Gegl
from gi.repository import GimpUi
from gi.repository import GLib
from gi.repository import GObject
from gi.repository import Gio
from gi.repository import Gtk
from gi.repository import Gdk
from gi.repository import GdkPixbuf
from gi.repository import Pango

BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

RATIOS = ["1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9"]
WIDE_RATIOS = RATIOS + ["1:4", "4:1", "1:8", "8:1"]

# "sizes" is empty for models with a single fixed output size.
# "mask" marks models that accept a BASE_IMAGE + MASK pair.
# "transparency" marks models that can return an alpha channel.
MODELS = {
    "Nano Banana 3": {
        "id": "gemini-nano-banana-3", "sizes": ["1K", "2K", "4K", "8K"], "ratios": WIDE_RATIOS, "mask": True, "transparency": True},
    "Nano Banana 2": {
        "id": "gemini-3.1-flash-image", "sizes": ["1K", "2K", "4K"], "ratios": WIDE_RATIOS, "mask": False, "transparency": False},
    "Nano Banana Pro": {
        "id": "gemini-3-pro-image", "sizes": ["1K", "2K", "4K"], "ratios": RATIOS, "mask": False, "transparency": False},
    "Nano Banana": {
        "id": "gemini-2.5-flash-image", "sizes": [], "ratios": RATIOS, "mask": False, "transparency": False},
}
DEFAULT_MODEL = "Nano Banana 3"
# The only model that can split an image into layers and upscale
LAYER_MODEL = UPSCALE_MODEL = "Nano Banana 3"

AUTO_SIZE = "Auto"
SIZE_PIXELS = {"1K": 1024, "2K": 2048, "4K": 4096, "8K": 8192}
AUTO_SIZE_LIMIT = "4K"  # 8K is expensive, so it has to be chosen explicitly
AUTO_SPLIT_SIZE_LIMIT = "2K"  # Lower, because every layer is billed as an image

API_KEY_ENV = "GEMINI_API_KEY"
KEY_PROCEDURE = "set-nano-banana-api-key"
EDIT_PROCEDURE = "edit-with-nano-banana"
GENERATE_PROCEDURE = "generate-with-nano-banana"
SPLIT_PROCEDURE = "split-layers-with-nano-banana"

REFERENCE_EXTENSIONS = (".png", ".jpg", ".jpeg")
PASTED_PREFIX = "pasted-"
PASTED_KEEP_SECONDS = 24 * 60 * 60

# Limits for the base image of a masked edit: at least 512x512, at most about 2K
MASK_BASE_MIN_SIDE = 512
MASK_BASE_MAX_PIXELS = 3_900_000

# The API returns 3 to 6 layers, the first one is the background
SPLIT_MIN_ELEMENTS, SPLIT_MAX_ELEMENTS = 2, 5
SPLIT_EXAMPLES = ["the wooden chair", "the coffee mug with its shadow", "the title text"]

# Limits for upscaling
UPSCALE_LARGE_PIXELS = 2048 * 32 * 32
UPSCALE_MIN_FACTOR = 1.1  # Less isn't worth paying for
UPSCALE_MIN_SIDE, UPSCALE_MAX_SIDE = 16, 16384
UPSCALE_MAX_PIXELS = 8192 * 8192
UPSCALE_MAX_RATIO = 8


def fit_ratio(width, height, ratios):
    """
    Find the supported aspect ratio that needs the least padding.

    Returns:
        (ratio, canvas_width, canvas_height), where the canvas encloses width x height.
    """
    best = None
    for ratio in ratios:
        a, b = map(int, ratio.split(":"))
        k = max(width / a, height / b)
        canvas_w, canvas_h = max(width, round(k * a)), max(height, round(k * b))
        if best is None or canvas_w * canvas_h < best[1] * best[2]:
            best = (ratio, canvas_w, canvas_h)
    ratio, canvas_w, canvas_h = best
    # A mismatch this small isn't visible, so don't add thin bars for it
    if canvas_w <= width * 1.01 and canvas_h <= height * 1.01:
        return ratio, width, height
    return best


def choose_size(requested, width, height, sizes, limit=AUTO_SIZE_LIMIT):
    """Return the imageSize to request, or None if the model has a fixed size."""
    if not sizes:
        return None
    if requested in sizes:
        return requested
    side = math.sqrt(width * height)
    allowed = [s for s in sizes if SIZE_PIXELS[s] <= SIZE_PIXELS[limit]]
    for size in allowed:
        if SIZE_PIXELS[size] * 1.1 >= side:
            return size
    return allowed[-1]


def place_span(start, length, canvas_length, low, high):
    """
    Center a canvas on the span [start, start + length), then shift it into
    [low, high) if it fits there, so real pixels are used instead of padding.
    """
    pos = start - (canvas_length - length) // 2
    if canvas_length <= high - low:
        pos = min(max(pos, low), high - canvas_length)
    return pos


def grow_span(start, end, margin, min_length, low, high):
    """Grow [start, end) by margin and to at least min_length, staying in [low, high)."""
    start, end = max(low, start - margin), min(high, end + margin)
    length = min(max(end - start, min_length), high - low)
    pos = place_span(start, end - start, length, low, high)
    return pos, pos + length


def image_part(path, reference_type=None):
    with open(path, "rb") as f:
        data = base64.b64encode(f.read()).decode("ascii")
    mime_type = "image/png" if path.lower().endswith(".png") else "image/jpeg"
    part = {"inlineData": {"mimeType": mime_type, "data": data}}
    if reference_type:
        part["imageMetadata"] = {"referenceType": reference_type}
    return part


def padding_note(transparent=False):
    border = "empty" if transparent else "plain black"
    return (f"\n\nThe {border} border around the source image is padding. "
            "Keep the framing, scale and position of the picture unchanged.")


def reference_parts(reference_image_paths):
    parts = []
    for i, ref_path in enumerate(reference_image_paths, 1):
        parts.append({"text": f"\nReference image {i}:"})
        parts.append(image_part(ref_path))
    return parts


def build_edit_parts(prompt, source_image_path, reference_image_paths, mask_path=None):
    if mask_path:
        parts = [image_part(source_image_path, "BASE_IMAGE"), image_part(mask_path, "MASK"), {"text": prompt}]
    else:
        parts = [{"text": prompt}, {"text": "\n\nSource image:"}, image_part(source_image_path)]
    return parts + reference_parts(reference_image_paths)


def result_name(prompt):
    """Name a result after its prompt, so several attempts are easy to tell apart."""
    return "Nano Banana: " + textwrap.shorten(prompt, 50, placeholder="...")


def build_split_prompt(elements):
    prompt = (f"Decompose this image into {len(elements) + 1} separate full-canvas registered layers, "
              "keeping every element at its EXACT original pixel coordinates and scale "
              "(do not re-center, enlarge, or crop any layer): "
              f"(1) the clean, fully inpainted background with these removed: {'; '.join(elements)}")
    for i, element in enumerate(elements, 2):
        prompt += f", ({i}) {element}, isolated at its exact original position and size on a transparent background"
    return prompt + "."


def build_payload(parts, modalities=("TEXT", "IMAGE"), thinking_level=None, **image_config):
    """Build a request body. Entries of image_config that are None are left out."""
    image_config = {key: value for key, value in image_config.items() if value is not None}
    generation_config = {"responseModalities": list(modalities)}
    if thinking_level:
        generation_config["thinkingConfig"] = {"thinkingLevel": thinking_level}
    if image_config:
        generation_config["imageConfig"] = image_config
    return {"contents": [{"role": "user", "parts": parts}], "generationConfig": generation_config}


def extract_images(response):
    """
    Return a list of (bytes, mime type) for the images in an API response, in order.
    Draft images the model made while thinking are skipped.
    """
    candidate = (response.get("candidates") or [{}])[0]
    parts = [p for p in candidate.get("content", {}).get("parts", []) if not p.get("thought")]

    images = [p["inlineData"] for p in parts if "inlineData" in p]
    if images:
        return [(base64.b64decode(i["data"]), i.get("mimeType", "image/png")) for i in images]

    details = [
        response.get("promptFeedback", {}).get("blockReason"),
        candidate.get("finishReason"),
        candidate.get("finishMessage"),
        " ".join(p["text"] for p in parts if p.get("text")).strip(),
    ]
    raise Exception("The model returned no image. " + " - ".join(d for d in details if d))


def http_error_message(error):
    """Include the explanation from the response body, not only the status."""
    message = error.reason
    try:
        message = json.loads(error.read().decode("utf-8"))["error"]["message"]
    except Exception:
        pass
    return f"HTTP Error {error.code}: {message}"


class Canceled(Exception):
    """Raised when the user cancels a request."""


def call_nano_banana_api(api_key, model, payload, output_dir, on_wait=None) -> list[str]:
    """
    Generate images using Nano Banana API.
    Args:
        api_key: API key for authentication.
        model: Name of the model in MODELS.
        payload: Request body, see build_payload.
        output_dir: Directory to write the generated images to.
        on_wait: Function called repeatedly while waiting, to show progress. It can raise an exception
            to stop waiting. Without it, the progress is shown in GIMP's main window.

    Returns:
        Paths to the generated image files, in the order the API returned them.
    """
    generation_config = payload["generationConfig"]
    slow = (generation_config.get("imageConfig", {}).get("imageSize") in ("4K", "8K")
            or "thinkingConfig" in generation_config)
    timeout = 600 if slow else 300

    req = urllib.request.Request(
        f"{BASE_URL}/{MODELS[model]['id']}:generateContent",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )

    api_result = {"paths": [], "error": ""}

    def api_thread_func():
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                images = extract_images(json.loads(response.read().decode("utf-8")))
            for i, (img_data, mime_type) in enumerate(images):
                suffix = ".jpg" if mime_type == "image/jpeg" else ".png"
                result_path = os.path.join(output_dir, f"result-{i}{suffix}")
                with open(result_path, "wb") as out:
                    out.write(img_data)
                api_result["paths"].append(result_path)
        except urllib.error.HTTPError as e:
            api_result["error"] = http_error_message(e)
        except TimeoutError:
            api_result["error"] = f"No response from the API after {timeout} seconds"
        except urllib.error.URLError as e:
            api_result["error"] = f"Connection Error: {e.reason}"
        except Exception as e:
            api_result["error"] = str(e) or type(e).__name__

    # Daemon, so a pending request can't keep the plug-in process alive
    thread = threading.Thread(target=api_thread_func, daemon=True)
    thread.start()

    if not on_wait:
        Gimp.progress_set_text("Waiting for Nano Banana API response...")
    while thread.is_alive():
        # Process events to keep the UI responsive. Limited, so a stream of them can't block the loop.
        for _ in range(100):
            if not GLib.MainContext.default().iteration(False):
                break
        if on_wait:
            on_wait()
        else:
            Gimp.progress_pulse()
        time.sleep(0.1)

    if api_result["error"]:
        raise Exception(api_result["error"])

    return api_result["paths"]


def save_png(image, path):
    Gimp.file_save(Gimp.RunMode.NONINTERACTIVE, image, Gio.File.new_for_path(path))


def add_flat_copy(drawable, offsets, temp_image):
    """Copy a drawable into temp_image as a plain layer: mask applied, fully visible, normal mode."""
    layer = Gimp.Layer.new_from_drawable(drawable, temp_image)
    temp_image.insert_layer(layer, None, 0)
    layer.set_offsets(*offsets)
    layer.set_visible(True)
    layer.set_opacity(100)
    layer.set_mode(Gimp.LayerMode.NORMAL)
    if layer.get_mask():
        if not layer.has_alpha():
            layer.add_alpha()
        layer.remove_mask(Gimp.MaskApplyMode.APPLY if layer.get_apply_mask() else Gimp.MaskApplyMode.DISCARD)
    return layer


def export_canvas(image, drawable, offsets, canvas, export_size, path, as_mask=False, keep_alpha=False):
    """
    Save the part of a drawable inside the canvas rectangle as a PNG.
    Anything in the canvas that the drawable doesn't cover becomes black, or transparent with keep_alpha.

    Args:
        offsets: Position of the drawable, in image coordinates.
        canvas: (x, y, width, height), in image coordinates. May reach outside the image.
        export_size: (width, height) of the saved file.
        as_mask: Save as pure black and white, with everything above black turned white.
        keep_alpha: Save with an alpha channel.
    """
    x, y, width, height = canvas
    temp_image = Gimp.Image.new(image.get_width(), image.get_height(), Gimp.ImageBaseType.RGB)
    try:
        layer = add_flat_copy(drawable, offsets, temp_image)
        temp_image.resize(width, height, -x, -y)
        if keep_alpha:
            if not layer.has_alpha():
                layer.add_alpha()
            layer.resize_to_image_size()
        else:
            Gimp.context_set_background(Gegl.Color.new("#000000"))
            layer = temp_image.flatten()
        if (width, height) != tuple(export_size):
            Gimp.context_set_interpolation(Gimp.InterpolationType.CUBIC)
            temp_image.scale(*export_size)
        if as_mask:
            layer.threshold(Gimp.HistogramChannel.VALUE, 1 / 255, 1.0)
        save_png(temp_image, path)
    finally:
        temp_image.delete()


def opaque_bounds(image, layer):
    """Bounds (x1, y1, x2, y2) of the layer's non-transparent pixels, in image coordinates."""
    _, off_x, off_y = layer.get_offsets()
    temp_image = Gimp.Image.new(image.get_width(), image.get_height(), Gimp.ImageBaseType.RGB)
    try:
        temp_layer = add_flat_copy(layer, (off_x, off_y), temp_image)
        temp_image.select_item(Gimp.ChannelOps.REPLACE, temp_layer)
        success, non_empty, x1, y1, x2, y2 = Gimp.Selection.bounds(temp_image)
    finally:
        temp_image.delete()
    if success and non_empty:
        return x1, y1, x2, y2
    return off_x, off_y, off_x + layer.get_width(), off_y + layer.get_height()


def visible_layer_bounds(image, layer):
    """Bounds (x1, y1, x2, y2) of the part of the layer inside the image."""
    _, off_x, off_y = layer.get_offsets()
    x1, y1 = max(0, off_x), max(0, off_y)
    x2 = min(image.get_width(), off_x + layer.get_width())
    y2 = min(image.get_height(), off_y + layer.get_height())
    if x1 >= x2 or y1 >= y2:
        raise Exception("The selected layer is outside the image")
    return x1, y1, x2, y2


def selection_bounds(image, layer):
    """Bounds of the selected part of the layer, in image coordinates, or None if there is none."""
    _, off_x, off_y = layer.get_offsets()
    _, non_empty, x1, y1, x2, y2 = Gimp.Selection.bounds(image)
    x1, y1 = max(x1, off_x), max(y1, off_y)
    x2, y2 = min(x2, off_x + layer.get_width()), min(y2, off_y + layer.get_height())
    if not non_empty or x1 >= x2 or y1 >= y2:
        return None
    return x1, y1, x2, y2


def fit_canvas(area, limits, ratios):
    """
    Extend an area to a supported aspect ratio.

    Args:
        area: (x1, y1, x2, y2) that has to be inside the canvas.
        limits: (x1, y1, x2, y2) of the real pixels that can be used instead of padding.

    Returns:
        (ratio, canvas, padded), where canvas is (x, y, width, height).
    """
    x1, y1, x2, y2 = area
    left, top, right, bottom = limits
    ratio, width, height = fit_ratio(x2 - x1, y2 - y1, ratios)
    x = place_span(x1, x2 - x1, width, left, right)
    y = place_span(y1, y2 - y1, height, top, bottom)
    return ratio, (x, y, width, height), width > right - left or height > bottom - top


def shape_masks(layer):
    """Masks that reproduce the layer's transparency: its alpha channel and its layer mask."""
    masks = [layer.create_mask(Gimp.AddMaskType.ALPHA)]
    if layer.get_mask() and layer.get_apply_mask():
        mask_layer = Gimp.Layer.new_from_drawable(layer.get_mask(), layer.get_image())
        masks.append(mask_layer.create_mask(Gimp.AddMaskType.COPY))
        mask_layer.delete()
    return masks


def apply_masks(layer, masks):
    for mask in masks:
        layer.add_mask(mask)
        layer.remove_mask(Gimp.MaskApplyMode.APPLY)


def load_image(path):
    return Gimp.file_load(Gimp.RunMode.NONINTERACTIVE, Gio.File.new_for_path(path))


def load_result(image, path, width, height, name, interpolation):
    """Load a generated image as a new layer of the given size, without inserting it."""
    result = load_image(path)
    try:
        if (result.get_width(), result.get_height()) != (width, height):
            Gimp.context_set_interpolation(INTERPOLATION_TYPES[interpolation])
            result.scale(width, height)
        new_layer = Gimp.Layer.new_from_drawable(result.get_layers()[0], image)
    finally:
        result.delete()
    new_layer.set_name(name)
    return new_layer


def open_result(path, name):
    """
    Load a generated image as the only layer of a new image, whose undo history is disabled.
    It's copied to a fresh image, because the loaded one is tied to the temporary file.

    Returns:
        (image, layer)
    """
    result = load_image(path)
    image = Gimp.Image.new(result.get_width(), result.get_height(), Gimp.ImageBaseType.RGB)
    image.undo_disable()
    layer = Gimp.Layer.new_from_drawable(result.get_layers()[0], image)
    result.delete()
    layer.set_name(name)
    image.insert_layer(layer, None, 0)
    return image, layer


def layer_box(layer):
    """Position and size of a layer: (x, y, width, height)."""
    _, off_x, off_y = layer.get_offsets()
    return off_x, off_y, layer.get_width(), layer.get_height()


def insert_result(image, path, canvas, box, name, interpolation, parent=None, position=0):
    """Insert a generated image as a new layer with the size and position of the source layer, see layer_box."""
    canvas_x, canvas_y, canvas_w, canvas_h = canvas
    off_x, off_y, width, height = box
    new_layer = load_result(image, path, canvas_w, canvas_h, name, interpolation)
    image.insert_layer(new_layer, parent, position)
    if not new_layer.has_alpha():
        new_layer.add_alpha()
    # Cut off the padding and match the source layer's size and position
    new_layer.resize(width, height, canvas_x - off_x, canvas_y - off_y)
    new_layer.set_offsets(off_x, off_y)
    return new_layer


def log_request(model, canvas, export_size, payload, prompt=""):
    """Log a request. export_size is None if no image is sent."""
    Gimp.message(
        f"Calling Nano Banana API:\n"
        f"model: {model} ({MODELS[model]['id']})\n"
        f"prompt: {prompt}\n"
        f"area: {canvas}, sent as {export_size or 'no source image'}\n"
        f"config: {payload['generationConfig']}"
    )


def flatten_layers(layers):
    """Yield layers and everything inside layer groups, in a fixed order."""
    for layer in layers:
        yield layer
        if layer.is_group():
            yield from flatten_layers(layer.get_children())


class Attempts:
    """
    Keeps track of what a dialog did to an image while it was open, so that
    trying again starts from the original layers instead of the last result.
    """

    def __init__(self):
        self.results = []
        self.replaced = []
        self.selected = []
        self.hide_earlier = True

    def original_visibility(self):
        """Return [(layer, visible)] for the layers to change before trying again."""
        if not self.hide_earlier:
            return []
        return ([(layer, False) for layer in self.results if layer.is_valid()]
                + [(layer, True) for layer in self.replaced if layer.is_valid()])

    def restore(self):
        """Hide the earlier results and show the layers that they replaced."""
        for layer, visible in self.original_visibility():
            layer.set_visible(visible)
        if self.hide_earlier:
            self.replaced = []

    def hide_replaced(self, layers):
        for layer in layers:
            if layer.is_valid() and layer.get_visible():
                layer.set_visible(False)
                self.replaced.append(layer)

    def place_above(self, image, layer):
        """
        Find the place right above a layer, or above the earlier results that are already there.

        Returns:
            (parent group or None, position), for Gimp.Image.insert_layer.
        """
        if layer is None or not layer.is_valid():
            return None, 0
        parent = layer.get_parent()
        siblings = [item.get_id() for item in (parent.get_children() if parent else image.get_layers())]
        results = {result.get_id() for result in self.results if result.is_valid()}
        position = siblings.index(layer.get_id())
        while position > 0 and siblings[position - 1] in results:
            position -= 1
        return parent, position

    def visible_copy(self, image):
        """
        Merge everything visible, apart from earlier results. The image isn't changed.

        Returns:
            (merged layer that isn't inserted into the image, top-level layers it was made of)
        """
        visibility = {layer.get_id(): visible for layer, visible in self.original_visibility()}
        layers = [layer for layer in image.get_layers() if visibility.get(layer.get_id(), layer.get_visible())]
        if not layers:
            raise Exception("The image has no visible layers")
        if not visibility:
            return Gimp.Layer.new_from_visible(image, image, "Visible"), layers

        copy = image.duplicate()
        try:
            for original, layer in zip(flatten_layers(image.get_layers()), flatten_layers(copy.get_layers())):
                if original.get_id() in visibility:
                    layer.set_visible(visibility[original.get_id()])
            return Gimp.Layer.new_from_visible(copy, image, "Visible"), layers
        finally:
            copy.delete()


def check_image(image):
    if not image.is_valid():
        raise Exception("The image was closed")


def edit_layer(image, layer, settings):
    """Send the layer, or everything visible, to the API and insert the result as a new layer."""
    if not settings["use_visible"]:
        return edit_source(image, layer, [layer], settings, above=layer)
    source, visible_layers = settings["attempts"].visible_copy(image)
    try:
        return edit_source(image, source, visible_layers, settings)
    finally:
        if source.is_valid():
            source.delete()


def edit_source(image, source, replaced_layers, settings, above=None):
    """
    Edit the pixels of a source layer.

    Args:
        source: Layer to send. It doesn't have to be inserted into the image.
        replaced_layers: Layers to hide if the result has its own transparency.
        above: Layer to insert the result above. By default it's inserted at the top.
    """
    model = MODELS[settings["model"]]
    attempts = settings["attempts"]
    box = layer_box(source)
    off_x, off_y = box[:2]
    use_selection = settings["use_selection"] and not Gimp.Selection.is_empty(image)
    transparent = settings["transparent"] and model["transparency"]

    # 1. Choose the area to send
    if use_selection:
        selected = selection_bounds(image, source)
        if selected is None:
            raise Exception("The selection doesn't overlap the source")
        sx1, sy1, sx2, sy2 = selected
        limits = visible_layer_bounds(image, source)
        left, top, right, bottom = limits
        # Include surroundings, so the model can match them
        margin = max(128, max(sx2 - sx1, sy2 - sy1) // 2)
        x1, x2 = grow_span(sx1, sx2, margin, MASK_BASE_MIN_SIDE, left, right)
        y1, y2 = grow_span(sy1, sy2, margin, MASK_BASE_MIN_SIDE, top, bottom)
        area = (x1, y1, x2, y2)
    elif transparent:
        # The shape may change, so leave room for it
        area = limits = visible_layer_bounds(image, source)
    else:
        area = limits = opaque_bounds(image, source)

    # 2. Extend it to an aspect ratio the model supports
    ratio, canvas, padded = fit_canvas(area, limits, model["ratios"])
    canvas_w, canvas_h = canvas[2:]
    image_size = choose_size(settings["size"], canvas_w, canvas_h, model["sizes"])

    # A mask keeps the rest of the image as it is, which contradicts a transparent background.
    # The result is limited to the selection below either way.
    send_mask = use_selection and model["mask"] and not transparent
    export_size = (canvas_w, canvas_h)
    if send_mask:
        scale = max(1, MASK_BASE_MIN_SIDE / min(canvas_w, canvas_h))
        scale = min(scale, math.sqrt(MASK_BASE_MAX_PIXELS / (canvas_w * canvas_h)))
        export_size = (round(canvas_w * scale), round(canvas_h * scale))

    masks = [] if transparent else shape_masks(source)
    selection_mask = source.create_mask(Gimp.AddMaskType.SELECTION) if use_selection else None

    with tempfile.TemporaryDirectory(prefix="nano-banana-", ignore_cleanup_errors=True) as temp_dir:
        # 3. Export the image, and the mask if the model supports it
        source_path = os.path.join(temp_dir, "source.png")
        export_canvas(image, source, (off_x, off_y), canvas, export_size, source_path, keep_alpha=transparent)
        mask_path = None
        if send_mask:
            mask_path = os.path.join(temp_dir, "mask.png")
            export_canvas(image, selection_mask, (off_x, off_y), canvas, export_size, mask_path, as_mask=True)

        # 4. Call API
        prompt = settings["prompt"] + (padding_note(transparent) if padded else "")
        payload = build_payload(
            build_edit_parts(prompt, source_path, settings["reference_images"], mask_path),
            aspectRatio=None if send_mask else ratio,  # a masked edit follows the base image
            imageSize=image_size,
            background="TRANSPARENT" if transparent else None,
        )
        log_request(settings["model"], canvas, export_size, payload, prompt)
        result_paths = call_nano_banana_api(
            settings["api_key"], settings["model"], payload, temp_dir, settings["on_wait"])

        # 5. Insert the result as a new layer
        check_image(image)
        image.undo_group_start()
        try:
            attempts.restore()
            parent, position = attempts.place_above(image, above)
            new_layer = insert_result(
                image, result_paths[-1], canvas, box, result_name(settings["prompt"]), settings["interpolation"],
                parent, position)
            apply_masks(new_layer, masks)
            # Hide everything outside the selection. Kept as a layer mask, so it can be adjusted.
            if selection_mask:
                new_layer.add_mask(selection_mask)
            elif transparent:
                # They would show through the transparent parts
                attempts.hide_replaced(replaced_layers)
            attempts.results.append(new_layer)
        finally:
            image.undo_group_end()

    return new_layer


def request_picture(settings, ratio, image_size, canvas, output_dir):
    """Create a picture from the prompt and reference images. Returns the path of the result."""
    transparent = settings["transparent"] and MODELS[settings["model"]]["transparency"]
    payload = build_payload(
        [{"text": settings["prompt"]}] + reference_parts(settings["reference_images"]),
        aspectRatio=ratio, imageSize=image_size, background="TRANSPARENT" if transparent else None)
    log_request(settings["model"], canvas, None, payload, settings["prompt"])
    return call_nano_banana_api(
        settings["api_key"], settings["model"], payload, output_dir, settings["on_wait"])[-1]


def generate_image(settings):
    """Create a picture from the prompt and return it as a new image."""
    image_size = settings["size"] if settings["size"] in MODELS[settings["model"]]["sizes"] else None
    with tempfile.TemporaryDirectory(prefix="nano-banana-", ignore_cleanup_errors=True) as temp_dir:
        result_path = request_picture(settings, settings["ratio"], image_size, "new image", temp_dir)
        image, _ = open_result(result_path, result_name(settings["prompt"]))
        image.undo_enable()
    return image


def generate_layer(image, settings):
    """Create a picture from the prompt and insert it as a new layer that covers the image."""
    model = MODELS[settings["model"]]
    width, height = image.get_width(), image.get_height()
    ratio, canvas_w, canvas_h = fit_ratio(width, height, model["ratios"])
    # Centered. If the image has another aspect ratio, the layer is larger than the image, so it can be moved.
    canvas = ((width - canvas_w) // 2, (height - canvas_h) // 2, canvas_w, canvas_h)
    image_size = choose_size(settings["size"], canvas_w, canvas_h, model["sizes"])

    with tempfile.TemporaryDirectory(prefix="nano-banana-", ignore_cleanup_errors=True) as temp_dir:
        result_path = request_picture(settings, ratio, image_size, canvas, temp_dir)
        check_image(image)
        image.undo_group_start()
        try:
            settings["attempts"].restore()
            new_layer = load_result(
                image, result_path, canvas_w, canvas_h, result_name(settings["prompt"]), settings["interpolation"])
            image.insert_layer(new_layer, None, 0)
            new_layer.set_offsets(*canvas[:2])
            settings["attempts"].results.append(new_layer)
        finally:
            image.undo_group_end()

    return new_layer


def parse_elements(text):
    return [line.strip() for line in text.splitlines() if line.strip()]


def split_layer(image, layer, settings):
    """
    Split the layer into a background and one layer per element, and insert them as a group.

    Returns:
        (group, warning), where warning is empty if the API returned the expected number of layers.
    """
    elements = parse_elements(settings["split_elements"])
    if not SPLIT_MIN_ELEMENTS <= len(elements) <= SPLIT_MAX_ELEMENTS:
        raise Exception(f"List {SPLIT_MIN_ELEMENTS} to {SPLIT_MAX_ELEMENTS} elements")

    model = MODELS[LAYER_MODEL]
    _, off_x, off_y = layer.get_offsets()
    box = layer_box(layer)
    area = opaque_bounds(image, layer)
    ratio, canvas, padded = fit_canvas(area, area, model["ratios"])
    size = canvas[2:]
    image_size = choose_size(settings["split_size"], *size, model["sizes"], AUTO_SPLIT_SIZE_LIMIT)

    with tempfile.TemporaryDirectory(prefix="nano-banana-", ignore_cleanup_errors=True) as temp_dir:
        source_path = os.path.join(temp_dir, "source.png")
        export_canvas(image, layer, (off_x, off_y), canvas, size, source_path)

        prompt = build_split_prompt(elements) + (padding_note() if padded else "")
        payload = build_payload([image_part(source_path), {"text": prompt}], thinking_level="HIGH",
                                background="AUTO", aspectRatio=ratio, imageSize=image_size)
        log_request(LAYER_MODEL, canvas, size, payload, prompt)
        result_paths = call_nano_banana_api(settings["api_key"], LAYER_MODEL, payload, temp_dir)

        names = ["Background"] + elements
        image.undo_group_start()
        try:
            group = Gimp.GroupLayer.new(image, "Nano Banana layers")
            image.insert_layer(group, None, 0)
            for i, result_path in enumerate(result_paths):  # bottom to top
                name = names[i] if i < len(names) else f"Layer {i + 1}"
                new_layer = insert_result(image, result_path, canvas, box, name, settings["interpolation"], group)
                apply_masks(new_layer, shape_masks(layer))
        finally:
            image.undo_group_end()

    warning = ""
    if len(result_paths) != len(names):
        warning = (f"Asked for {len(names)} layers, but the model returned {len(result_paths)}. "
                   "The layer names may not match their content.")
    return group, warning


def upscale_factors(width, height):
    """
    Return {imageSize: enlargement factor} for the sizes that make an image of this size larger.

    imageSize isn't the size of the result. It selects an upscaler with a fixed factor,
    and the result is capped at the pixel count of that size.
    """
    # The API counts patches of 32x32 px. Larger images use different upscalers.
    is_large = width * height > UPSCALE_LARGE_PIXELS
    factors = {"2K": 2, "4K": 2 if is_large else 4}
    if is_large or max(width, height) >= 4096:
        factors["8K"] = 4
    side = math.sqrt(width * height)
    factors = {size: min(factor, SIZE_PIXELS[size] / side) for size, factor in factors.items()}
    return {size: factor for size, factor in factors.items() if factor >= UPSCALE_MIN_FACTOR}


def upscale_label(width, height, factor):
    return f"{factor:.2g}\u00d7 (about {round(width * factor)} x {round(height * factor)} px)"


def check_upscale(width, height):
    """Raise an exception if the API can't upscale an image of this size."""
    if min(width, height) < UPSCALE_MIN_SIDE or max(width, height) > UPSCALE_MAX_SIDE:
        raise Exception(f"To upscale a layer, its sides must be {UPSCALE_MIN_SIDE} to {UPSCALE_MAX_SIDE} px")
    if max(width, height) > UPSCALE_MAX_RATIO * min(width, height):
        raise Exception(f"The layer is too narrow to upscale. The limit is {UPSCALE_MAX_RATIO}:1.")
    if width * height > UPSCALE_MAX_PIXELS or not upscale_factors(width, height):
        raise Exception("The layer is already too large to upscale")


def upscale_layer(image, layer, settings):
    """Upscale the layer and return the result as a new image."""
    width, height = layer.get_width(), layer.get_height()
    check_upscale(width, height)
    _, off_x, off_y = layer.get_offsets()
    has_transparency = layer.has_alpha() or layer.get_mask() is not None

    with tempfile.TemporaryDirectory(prefix="nano-banana-", ignore_cleanup_errors=True) as temp_dir:
        source_path = os.path.join(temp_dir, "source.png")
        canvas = (off_x, off_y, width, height)
        export_canvas(image, layer, (off_x, off_y), canvas, (width, height), source_path, keep_alpha=has_transparency)

        # Text or an aspect ratio would be rejected here
        payload = build_payload([image_part(source_path)], modalities=["IMAGE"],
                                task="UPSCALE", imageSize=settings["upscale_size"])
        log_request(UPSCALE_MODEL, canvas, (width, height), payload)
        result_path = call_nano_banana_api(settings["api_key"], UPSCALE_MODEL, payload, temp_dir)[-1]

        new_image, new_layer = open_result(result_path, f"{layer.get_name()} (upscaled)")

        if has_transparency and not new_layer.has_alpha():
            # The API returned an opaque image, so restore the transparency from the source
            source = load_image(source_path)
            Gimp.context_set_interpolation(Gimp.InterpolationType.CUBIC)
            source.scale(new_image.get_width(), new_image.get_height())
            source_mask = source.get_layers()[0].create_mask(Gimp.AddMaskType.ALPHA)
            mask_layer = Gimp.Layer.new_from_drawable(source_mask, new_image)
            source.delete()
            new_layer.add_alpha()
            apply_masks(new_layer, [mask_layer.create_mask(Gimp.AddMaskType.COPY)])
            mask_layer.delete()
        new_image.undo_enable()

    return new_image


INTERPOLATION_TYPES = {
    "None": Gimp.InterpolationType.NONE,
    "Linear": Gimp.InterpolationType.LINEAR,
    "Cubic": Gimp.InterpolationType.CUBIC,
    "NoHalo": Gimp.InterpolationType.NOHALO,
    "LoHalo": Gimp.InterpolationType.LOHALO,
}


def fill_combo(combo, options, active):
    """Replace the options. The first one is used if the active one isn't available."""
    combo.remove_all()
    for option in options:
        combo.append_text(option)
    combo.set_active(options.index(active) if active in options else 0)


def make_combo(options, active):
    combo = Gtk.ComboBoxText()
    combo.set_hexpand(True)
    fill_combo(combo, options, active)
    return combo


def icon_button(icon_name, label=None):
    """Create a button with one of GIMP's own icons, and text next to it if there is a label."""
    button = Gtk.Button(label=label)
    icon = Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.BUTTON)
    if label:
        icon.set_margin_end(6)
    button.set_image(icon)
    button.set_always_show_image(True)
    # By default it's aligned with the text's baseline, which is too low. The button resets this
    # when the icon is added, so it has to come last.
    icon.set_valign(Gtk.Align.CENTER)
    if label:
        # GTK sets this only for buttons without an icon, and GIMP's theme needs it for the hover color
        button.get_style_context().add_class("text-button")
    return button


class ElementList(Gtk.Box):
    """A list of text fields that can be added and removed, for the elements to separate."""

    def __init__(self, dialog, elements, on_change):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.dialog = dialog
        self.on_change = lambda: None  # Nothing to report until the list is complete
        self.entries = []

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_min_content_height(190)  # Enough for the maximum number of elements
        self.pack_start(scrolled, True, True, 0)
        self.rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        scrolled.add(self.rows)

        self.btn_add = icon_button("list-add", "Add Element")
        self.btn_add.connect("clicked", lambda _button: self.focus(self.insert(len(self.entries))))
        self.pack_start(self.btn_add, False, False, 0)

        for element in elements + [""] * (SPLIT_MIN_ELEMENTS - len(elements)):
            self.insert(len(self.entries), element)
        self.on_change = on_change

    def get_text(self):
        """The elements, one per line."""
        return "\n".join(parse_elements("\n".join(entry.get_text() for entry in self.entries)))

    def insert(self, position, text=""):
        entry = Gtk.Entry(text=text)
        entry.set_property("truncate-multiline", True)
        entry.set_placeholder_text(f"For example: {SPLIT_EXAMPLES[len(self.entries) % len(SPLIT_EXAMPLES)]}")
        entry.connect("changed", lambda _entry: self.on_change())
        entry.connect("activate", self.go_to_next)
        entry.connect("paste-clipboard", self.paste_lines)
        run_on_ctrl_enter(entry, self.dialog)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        row.pack_start(entry, True, True, 0)
        btn_remove = icon_button("edit-delete")
        btn_remove.connect("clicked", self.remove_entry, entry)
        row.pack_start(btn_remove, False, False, 0)
        self.rows.pack_start(row, False, False, 0)
        self.rows.reorder_child(row, position)
        self.entries.insert(position, entry)
        row.show_all()
        self.update()
        return entry

    @staticmethod
    def focus(entry):
        """Put the cursor at the end. By default the text would be selected, and easy to overwrite by accident."""
        entry.grab_focus_without_selecting()
        entry.set_position(-1)

    def remove_entry(self, _button, entry):
        position = self.entries.index(entry)
        self.entries.remove(entry)
        self.rows.remove(entry.get_parent())
        self.focus(self.entries[min(position, len(self.entries) - 1)])
        self.update()

    def update(self):
        self.btn_add.set_sensitive(len(self.entries) < SPLIT_MAX_ELEMENTS)
        self.btn_add.set_tooltip_text(
            "" if self.btn_add.get_sensitive() else f"No more than {SPLIT_MAX_ELEMENTS} elements are possible.")
        can_remove = len(self.entries) > SPLIT_MIN_ELEMENTS
        for row in self.rows.get_children():
            btn_remove = row.get_children()[1]
            btn_remove.set_sensitive(can_remove)
            btn_remove.set_tooltip_text(
                "Remove" if can_remove else f"At least {SPLIT_MIN_ELEMENTS} elements are needed.")
        self.on_change()

    def go_to_next(self, entry):
        """Enter moves to the next field, and adds one after the last."""
        position = self.entries.index(entry) + 1
        if position < len(self.entries):
            self.focus(self.entries[position])
        elif entry.get_text().strip() and position < SPLIT_MAX_ELEMENTS:
            self.focus(self.insert(position))

    def paste_lines(self, entry):
        """Put every line of a copied list into its own field. A single line is pasted as usual."""
        lines = parse_elements(Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).wait_for_text() or "")
        if len(lines) < 2:
            return
        entry.stop_emission_by_name("paste-clipboard")
        entry.delete_selection()
        position = self.entries.index(entry) + bool(entry.get_text().strip())
        for position, line in enumerate(lines, position):
            if position < len(self.entries) and not self.entries[position].get_text().strip():
                self.entries[position].set_text(line)
            else:
                self.insert(position, line)
        self.focus(self.entries[position])


def run_on_ctrl_enter(text_view, dialog):
    """Make Ctrl+Enter in a text field press the OK button, unless it's disabled."""
    ok_button = dialog.get_widget_for_response(Gtk.ResponseType.OK)
    ok_button.set_tooltip_text("Ctrl+Enter")

    def on_key_press(_widget, event):
        is_enter = event.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter)
        if not is_enter or not event.state & Gdk.ModifierType.CONTROL_MASK:
            return False
        if ok_button.get_sensitive():
            dialog.response(Gtk.ResponseType.OK)
        return True

    text_view.connect("key-press-event", on_key_press)


def read_clipboard_images(directory):
    """
    Get the image in the clipboard, or the image files that were copied in a file manager.

    Args:
        directory: Where to save an image that isn't a file yet.

    Returns:
        List of paths, empty if the clipboard has no image.
    """
    clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
    pixbuf = clipboard.wait_for_image()
    if pixbuf:
        _, data = pixbuf.save_to_bufferv("png", [], [])
        # Named after the content, so pasting the same image twice gives the same file
        path = os.path.join(directory, f"{PASTED_PREFIX}{hashlib.sha256(data).hexdigest()[:16]}.png")
        os.makedirs(directory, exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        return [path]

    paths = [Gio.File.new_for_uri(uri).get_path() for uri in clipboard.wait_for_uris() or []]
    return [path for path in paths if path and path.lower().endswith(REFERENCE_EXTENSIONS)]


def remove_unused_pasted(directory, used_paths):
    """Delete pasted images that aren't used anymore. Recent ones are kept, another dialog may have them."""
    if not os.path.isdir(directory):
        return
    used_names = {os.path.basename(path) for path in used_paths}
    for name in os.listdir(directory):
        path = os.path.join(directory, name)
        try:
            if (name.startswith(PASTED_PREFIX) and name not in used_names
                    and time.time() - os.path.getmtime(path) > PASTED_KEEP_SECONDS):
                os.remove(path)
        except OSError:
            pass


class NanoBananaPlugin(Gimp.PlugIn):

    PROCEDURES = {
        EDIT_PROCEDURE: (
            "Edit...",
            "Modify the image with Nano Banana AI",
            "Send prompt, source image, and reference images to Nano Banana API."),
        GENERATE_PROCEDURE: (
            "Generate...",
            "Create a picture from a text prompt with Nano Banana AI",
            "Send prompt and reference images to Nano Banana API, and insert the result as a new layer, "
            "or open it as a new image if no image is open."),
        SPLIT_PROCEDURE: (
            "Split into Layers...",
            "Split the layer into a background and separate elements with Nano Banana AI",
            "Send the layer and a list of elements to Nano Banana API, and insert the returned layers as a group."),
        "upscale-with-nano-banana": (
            "Upscale...",
            "Upscale the layer with Nano Banana AI",
            "Send the layer to Nano Banana API, and open the upscaled result as a new image."),
        KEY_PROCEDURE: (
            "API Key...",
            "Set the API key for Nano Banana AI",
            "Save the API key that the other Nano Banana commands use."),
    }

    def do_query_procedures(self):
        return list(self.PROCEDURES)

    def do_set_i18n(self, name):
        return False

    def do_create_procedure(self, name):
        label, blurb, description = self.PROCEDURES[name]
        if name == KEY_PROCEDURE:
            # A plain procedure, so it also works without an open image
            procedure = Gimp.Procedure.new(self, name, Gimp.PDBProcType.PLUGIN, self.run_key_setup, None)
            procedure.add_enum_argument("run-mode", "Run mode", "The run mode", Gimp.RunMode,
                                        Gimp.RunMode.INTERACTIVE, GObject.ParamFlags.READWRITE)
        else:
            procedure = Gimp.ImageProcedure.new(self, name, Gimp.PDBProcType.PLUGIN, self.run, None)
            procedure.set_image_types("*")
            if name == GENERATE_PROCEDURE:
                # It doesn't need a selected layer, or even an image
                procedure.set_sensitivity_mask(Gimp.ProcedureSensitivityMask.ALWAYS)

        procedure.set_menu_label(label)
        procedure.add_menu_path("<Image>/Filters/Nano Banana/")
        procedure.set_documentation(blurb, description, name)
        procedure.set_attribution("777-tanks", "777-tanks", "2026")

        return procedure

    def get_config_path(self):
        config_dir = Gimp.directory()
        nano_banana_dir = os.path.join(config_dir, "nano-banana")
        if not os.path.exists(nano_banana_dir):
            os.makedirs(nano_banana_dir)
        return os.path.join(nano_banana_dir, "config.json")

    def load_config(self):
        config_path = self.get_config_path()
        if os.path.exists(config_path):
            try:
                with open(config_path, "r") as f:
                    return json.load(f)
            except Exception:
                pass
        return {}

    def save_config(self, settings):
        """Update the saved settings. The dialogs share one config, and each saves only its own settings."""
        config_path = self.get_config_path()
        config = {**self.load_config(), **settings}
        try:
            # It contains the API key, so other users of the computer must not be able to read it
            with open(config_path, "w", opener=lambda path, flags: os.open(path, flags, 0o600)) as f:
                json.dump(config, f)
        except Exception as e:
            Gimp.message(f"Failed to save config: {e}")

    def get_api_key(self):
        """The saved API key, or the one from the environment. Empty if neither is set."""
        return self.load_config().get("api_key", "") or os.environ.get(API_KEY_ENV, "")

    def show_key_dialog(self):
        """Let the user change the API key. Returns False if canceled."""
        dialog, vbox = self.make_dialog("Nano Banana API Key", 450, 100)

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        vbox.pack_start(box, False, False, 0)
        box.pack_start(Gtk.Label(label="API Key:", xalign=0), False, False, 0)
        entry_key = Gtk.Entry()
        entry_key.set_visibility(False)
        entry_key.set_activates_default(True)
        entry_key.set_text(self.load_config().get("api_key", ""))
        box.pack_start(entry_key, True, True, 0)

        if os.environ.get(API_KEY_ENV):
            entry_key.set_placeholder_text(f"Using {API_KEY_ENV}")
            note = f"The {API_KEY_ENV} environment variable is set. It's used when this field is empty."
        else:
            note = (f"Saved as plain text in the plug-in config. To avoid that, leave this empty "
                    f"and set the {API_KEY_ENV} environment variable.")
        vbox.pack_start(Gtk.Label(label=note, xalign=0, wrap=True, max_width_chars=50), False, False, 0)

        dialog.set_default_response(Gtk.ResponseType.OK)
        dialog.show_all()
        response = dialog.run()
        api_key = entry_key.get_text().strip()
        dialog.destroy()

        if response != Gtk.ResponseType.OK:
            return False
        self.save_config({"api_key": api_key})
        return True

    def make_dialog(self, title, width, height, cancel_label="_Cancel", ok_label="_OK"):
        GimpUi.init(EDIT_PROCEDURE)
        dialog = GimpUi.Dialog(title=title, role="nano-banana")
        # Keep the dialog above GIMP's windows. On Windows, it's hidden while another program is active.
        GimpUi.window_set_transient(dialog)
        dialog.set_default_size(width, height)
        dialog.add_button(cancel_label, Gtk.ResponseType.CANCEL)
        dialog.add_button(ok_label, Gtk.ResponseType.OK)

        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        vbox.set_border_width(10)
        dialog.get_content_area().pack_start(vbox, True, True, 0)
        vbox.show()
        return dialog, vbox

    def finish_dialog(self, settings):
        """Save the settings, and return them together with the API key."""
        self.save_config(settings)
        return {**settings, "api_key": self.get_api_key()}

    def show_split_dialog(self):
        dialog, vbox = self.make_dialog("Split into Layers with Nano Banana", 500, 350)
        cached_config = self.load_config()

        grid = Gtk.Grid(column_spacing=10, row_spacing=5)
        vbox.pack_start(grid, False, False, 0)
        grid.attach(Gtk.Label(label="Output size:", xalign=0), 0, 0, 1, 1)
        combo_size = make_combo([AUTO_SIZE] + MODELS[LAYER_MODEL]["sizes"], cached_config.get("split_size", AUTO_SIZE))
        combo_size.set_tooltip_text(
            f"Every layer is billed as a separate image. Auto picks the smallest size that covers the layer, "
            f"up to {AUTO_SPLIT_SIZE_LIMIT}.")
        grid.attach(combo_size, 1, 0, 1, 1)

        grid.attach(Gtk.Label(label="Interpolation:", xalign=0), 0, 1, 1, 1)
        combo_interp = make_combo(list(INTERPOLATION_TYPES), cached_config.get("interpolation", "None"))
        grid.attach(combo_interp, 1, 1, 1, 1)

        label = Gtk.Label(xalign=0, wrap=True, label=(
            f"Elements to separate, {SPLIT_MIN_ELEMENTS} to {SPLIT_MAX_ELEMENTS}, from back to front. "
            f"The background is added automatically."))
        vbox.pack_start(label, False, False, 0)

        def update_ok():
            count = len(parse_elements(element_list.get_text()))
            dialog.set_response_sensitive(Gtk.ResponseType.OK, SPLIT_MIN_ELEMENTS <= count <= SPLIT_MAX_ELEMENTS)

        element_list = ElementList(dialog, parse_elements(cached_config.get("split_elements", "")), update_ok)
        vbox.pack_start(element_list, True, True, 0)
        update_ok()

        dialog.show_all()
        element_list.focus(element_list.entries[0])
        response = dialog.run()
        settings = {
            "split_size": combo_size.get_active_text(),
            "split_elements": element_list.get_text(),
            "interpolation": combo_interp.get_active_text(),
        }
        dialog.destroy()
        return response == Gtk.ResponseType.OK, self.finish_dialog(settings)

    def show_upscale_dialog(self, width, height):
        dialog, vbox = self.make_dialog("Upscale with Nano Banana", 400, 100)
        cached_config = self.load_config()

        grid = Gtk.Grid(column_spacing=10, row_spacing=5)
        vbox.pack_start(grid, False, False, 0)
        grid.attach(Gtk.Label(label="Current size:", xalign=0), 0, 0, 1, 1)
        grid.attach(Gtk.Label(label=f"{width} x {height} px", xalign=0), 1, 0, 1, 1)

        grid.attach(Gtk.Label(label="Enlarge:", xalign=0), 0, 1, 1, 1)
        factors = upscale_factors(width, height)
        sizes = list(factors)
        labels = [upscale_label(width, height, factor) for factor in factors.values()]
        cached_size = cached_config.get("upscale_size")
        combo_size = make_combo(labels, labels[sizes.index(cached_size)] if cached_size in sizes else None)
        combo_size.set_tooltip_text("Larger results cost more. The model sets the exact size, so it can differ slightly.")
        grid.attach(combo_size, 1, 1, 1, 1)
        vbox.pack_start(Gtk.Label(label="The result opens as a new image.", xalign=0), False, False, 0)

        dialog.show_all()
        combo_size.grab_focus()
        response = dialog.run()
        settings = {
            "upscale_size": sizes[combo_size.get_active()],
        }
        dialog.destroy()
        return response == Gtk.ResponseType.OK, self.finish_dialog(settings)

    def show_dialog(self, image, generate=False):
        """
        Show the Edit dialog, or with generate the variant for creating a picture from text.
        If image is None, that variant also asks for the shape of the picture.
        The dialog stays open until the user closes it, so the prompt can be adjusted and run again.

        Returns:
            True if there was at least one result.
        """
        new_image = image is None
        dialog, vbox = self.make_dialog(
            f"{'Generate' if generate else 'Edit'} with Nano Banana", 500, 600, "_Close", "_Run")
        # These describe the picture itself, so both dialogs remember their own
        prefix = "generate_" if generate else ""

        # Load cached config
        cached_config = self.load_config()
        cached_prompt = cached_config.get(prefix + "prompt", "")
        cached_ref_files = cached_config.get(prefix + "reference_images", [])
        cached_interpolation = cached_config.get("interpolation", "None")
        cached_model = cached_config.get("model", DEFAULT_MODEL)
        cached_size = cached_config.get("new_image_size" if new_image else "size", AUTO_SIZE)
        wants_selection = cached_config.get("use_selection", True)
        wants_transparent = cached_config.get(prefix + "transparent", False)

        # Settings grid
        grid = Gtk.Grid()
        grid.set_column_spacing(10)
        grid.set_row_spacing(5)
        vbox.pack_start(grid, False, False, 0)

        grid.attach(Gtk.Label(label="Model:", xalign=0), 0, 0, 1, 1)
        combo_model = Gtk.ComboBoxText()
        combo_model.set_hexpand(True)
        models = list(MODELS.keys())
        for m in models:
            combo_model.append_text(f"{m} ({MODELS[m]['id']})")
        if cached_model in models:
            combo_model.set_active(models.index(cached_model))
        else:
            combo_model.set_active(0)
        grid.attach(combo_model, 1, 0, 1, 1)

        grid.attach(Gtk.Label(label="Output size:", xalign=0), 0, 1, 1, 1)
        combo_size = Gtk.ComboBoxText()
        combo_size.set_hexpand(True)
        combo_size.set_tooltip_text(
            "Larger sizes cost more." if new_image else
            f"Larger sizes cost more. Auto picks the smallest size that covers "
            f"the {'image' if generate else 'edited area'}, "
            f"up to {AUTO_SIZE_LIMIT}.")
        grid.attach(combo_size, 1, 1, 1, 1)

        def update_sizes(_combo=None, wanted=None):
            """Offer only the sizes the chosen model supports."""
            sizes = MODELS[models[combo_model.get_active()]]["sizes"]
            if not new_image or not sizes:
                sizes = [AUTO_SIZE] + sizes
            fill_combo(combo_size, sizes, wanted or combo_size.get_active_text())
            combo_size.set_sensitive(len(sizes) > 1)

        update_sizes(wanted=cached_size)
        combo_model.connect("changed", update_sizes)

        check_transparent = Gtk.CheckButton(label="Transparent background")
        check_transparent.set_tooltip_text(
            "Describe only the subject in the prompt, not the background. Nano Banana 3 only." if generate else
            "The model creates the transparency, so the result can have a different shape than the layer. "
            "Without this, the layer's transparency is kept. Describe only the subject in the prompt, "
            "not the background. Nano Banana 3 only.")
        grid.attach(check_transparent, 1, 5, 1, 1)

        def remember_transparent(button):
            nonlocal wants_transparent
            if button.get_sensitive():
                wants_transparent = button.get_active()

        def update_transparent(_combo=None):
            """Untick the option for models without transparency, and restore it for the others."""
            supported = MODELS[models[combo_model.get_active()]]["transparency"]
            check_transparent.set_sensitive(False)
            check_transparent.set_active(supported and wants_transparent)
            check_transparent.set_sensitive(supported)

        update_transparent()
        check_transparent.connect("toggled", remember_transparent)
        combo_model.connect("changed", update_transparent)

        combo_interp = make_combo(list(INTERPOLATION_TYPES), cached_interpolation)
        combo_ratio = make_combo(
            MODELS[models[combo_model.get_active()]]["ratios"], cached_config.get("new_image_ratio"))
        combo_model.connect("changed", lambda _combo: fill_combo(
            combo_ratio, MODELS[models[combo_model.get_active()]]["ratios"], combo_ratio.get_active_text()))
        # A new image gets the size of the result, so nothing is scaled
        label, combo = ("Aspect ratio:", combo_ratio) if new_image else ("Interpolation:", combo_interp)
        grid.attach(Gtk.Label(label=label, xalign=0), 0, 2, 1, 1)
        grid.attach(combo, 1, 2, 1, 1)

        check_selection = Gtk.CheckButton(label="Edit only inside the selection")

        def remember_selection(button):
            nonlocal wants_selection
            if button.get_sensitive():
                wants_selection = button.get_active()

        def update_selection(*_args):
            """Untick the option without a selection. The selection can change while the dialog is open."""
            has_selection = image.is_valid() and not Gimp.Selection.is_empty(image)
            check_selection.set_sensitive(False)
            check_selection.set_active(has_selection and wants_selection)
            check_selection.set_sensitive(has_selection)
            check_selection.set_tooltip_text(
                "Sends the area around the selection and keeps everything outside it unchanged. "
                "Nano Banana 3 also receives the selection as a mask, unless the background is transparent."
                if has_selection else "Make a selection first to use this.")

        check_selection.connect("toggled", remember_selection)
        check_visible = Gtk.CheckButton(label="Use all visible layers")
        check_visible.set_active(cached_config.get("use_visible", False))
        check_visible.set_tooltip_text(
            "Sends everything you see in the image instead of only the selected layer. "
            "The result is still added as a new layer, and the other layers aren't changed.")
        if not generate:
            grid.attach(check_selection, 1, 3, 1, 1)
            grid.attach(check_visible, 1, 4, 1, 1)
            update_selection()
            dialog.connect("focus-in-event", update_selection)

        check_hide = Gtk.CheckButton(label="Hide earlier results")
        check_hide.set_active(cached_config.get("hide_earlier", True))
        check_hide.set_tooltip_text(
            "When you run this again, the results added since the dialog was opened are hidden and not sent along. "
            "Untick this to keep them visible, for example to edit several areas one after another.")
        if not new_image:
            grid.attach(check_hide, 1, 6, 1, 1)

        # Prompt
        vbox.pack_start(Gtk.Label(label="Prompt:", xalign=0), False, False, 0)
        scrolled_prompt = Gtk.ScrolledWindow()
        scrolled_prompt.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled_prompt.set_min_content_height(100)
        vbox.pack_start(scrolled_prompt, True, True, 0)

        text_view_prompt = Gtk.TextView()
        text_view_prompt.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        text_view_prompt.get_buffer().set_text(cached_prompt)
        scrolled_prompt.add(text_view_prompt)

        def get_prompt():
            buffer = text_view_prompt.get_buffer()
            return buffer.get_text(*buffer.get_bounds(), False)

        def update_ok(_buffer=None):
            dialog.set_response_sensitive(Gtk.ResponseType.OK, bool(get_prompt().strip()))

        text_view_prompt.get_buffer().connect("changed", update_ok)
        update_ok()
        run_on_ctrl_enter(text_view_prompt, dialog)

        # Reference images
        vbox.pack_start(Gtk.Label(label="Reference Images:", xalign=0), False, False, 0)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_min_content_height(150)
        vbox.pack_start(scrolled, True, True, 0)

        ref_list_box = Gtk.ListBox()
        scrolled.add(ref_list_box)

        ref_files = []

        def remove_ref(button, row, filename):
            ref_list_box.remove(row)
            ref_files.remove(filename)

        def add_ref_to_ui(filename):
            if filename not in ref_files:
                ref_files.append(filename)
                row = Gtk.ListBoxRow()
                hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
                try:
                    pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(filename, 64, 64, True)
                    preview = Gtk.Image.new_from_pixbuf(pixbuf)
                    hbox.pack_start(preview, False, False, 5)
                except Exception:
                    pass
                is_pasted = os.path.basename(filename).startswith(PASTED_PREFIX)
                label = Gtk.Label(label="Pasted image" if is_pasted else filename, xalign=0)
                label.set_ellipsize(Pango.EllipsizeMode.START)
                label.set_tooltip_text(filename)
                hbox.pack_start(label, True, True, 5)
                btn_remove = icon_button("edit-delete")
                btn_remove.set_tooltip_text("Remove")
                btn_remove.set_valign(Gtk.Align.CENTER)
                btn_remove.connect("clicked", remove_ref, row, filename)
                hbox.pack_start(btn_remove, False, False, 0)
                row.add(hbox)
                ref_list_box.add(row)
                row.show_all()

        for ref_file in cached_ref_files:
            if os.path.exists(ref_file):
                add_ref_to_ui(ref_file)

        def add_ref_file(button):
            file_chooser = Gtk.FileChooserDialog(
                title="Select Reference Image",
                parent=dialog,
                action=Gtk.FileChooserAction.OPEN,
            )
            file_chooser.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL, Gtk.STOCK_OPEN, Gtk.ResponseType.OK)
            file_chooser.set_select_multiple(True)

            filter_image = Gtk.FileFilter()
            filter_image.set_name("Images")
            filter_image.add_mime_type("image/png")
            filter_image.add_mime_type("image/jpeg")
            filter_image.add_pattern("*.png")
            filter_image.add_pattern("*.jpg")
            filter_image.add_pattern("*.jpeg")
            file_chooser.add_filter(filter_image)

            if file_chooser.run() == Gtk.ResponseType.OK:
                filenames = file_chooser.get_filenames()
                for filename in filenames:
                    add_ref_to_ui(filename)
            file_chooser.destroy()

        # Pasted images are kept with the settings, because the dialog remembers its reference images
        pasted_dir = os.path.join(os.path.dirname(self.get_config_path()), "pasted")
        remove_unused_pasted(
            pasted_dir, cached_config.get("reference_images", []) + cached_config.get("generate_reference_images", []))

        def paste_ref(_button=None):
            try:
                paths = read_clipboard_images(pasted_dir)
                status = "" if paths else "The clipboard has no image."
            except Exception as e:
                paths, status = [], f"Error: {e}"
            for path in paths:
                add_ref_to_ui(path)
            show_status(status)

        def paste_into_prompt(text_view):
            """Add a copied image as a reference. Text is pasted as usual."""
            clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            if clipboard.wait_is_image_available() and not clipboard.wait_is_text_available():
                text_view.stop_emission_by_name("paste-clipboard")
                paste_ref()

        text_view_prompt.connect("paste-clipboard", paste_into_prompt)

        box_add = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10, homogeneous=True)
        vbox.pack_start(box_add, False, False, 0)
        btn_add = icon_button("list-add", "Add Reference Image")
        btn_add.connect("clicked", add_ref_file)
        box_add.pack_start(btn_add, True, True, 0)
        btn_paste = icon_button("edit-paste", "Paste from Clipboard")
        btn_paste.set_tooltip_text("Add a copied image as a reference. Ctrl+V in the prompt does the same.")
        btn_paste.connect("clicked", paste_ref)
        box_add.pack_start(btn_paste, True, True, 0)

        # Status, below everything else. Hidden until there is something to show.
        status_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        status_box.set_border_width(10)
        status_box.set_no_show_all(True)
        dialog.get_content_area().pack_start(status_box, False, False, 0)
        progress_bar = Gtk.ProgressBar()
        label_status = Gtk.Label(xalign=0, wrap=True, max_width_chars=50, selectable=True)
        status_box.pack_start(progress_bar, False, False, 0)
        status_box.pack_start(label_status, False, False, 0)
        cancel_button = dialog.get_widget_for_response(Gtk.ResponseType.CANCEL)

        busy = canceled = closing = False

        def show_status(status):
            label_status.set_text(status)
            label_status.set_visible(bool(status))
            status_box.set_visible(busy or bool(status))

        def set_busy(value, status):
            nonlocal busy
            busy = value
            vbox.set_sensitive(not busy)
            if busy:
                dialog.set_response_sensitive(Gtk.ResponseType.OK, False)
            else:
                update_ok()
            cancel_button.set_label("_Cancel" if busy else "_Close")
            progress_bar.set_visible(busy)
            show_status(status)

        def on_response(_dialog, response):
            nonlocal canceled, closing
            if busy:
                canceled = True
                closing = response == Gtk.ResponseType.DELETE_EVENT

        def on_wait():
            progress_bar.pulse()
            if canceled:
                raise Canceled()

        def get_settings():
            own_settings = {
                "prompt": get_prompt(),
                "reference_images": list(ref_files),
                "transparent": wants_transparent,
            }
            if new_image:
                own_settings.update(size=combo_size.get_active_text(), ratio=combo_ratio.get_active_text())
            settings = {
                "model": models[combo_model.get_active()],
                "dialog_position": list(dialog.get_position()),
            }
            if not new_image:
                settings["interpolation"] = combo_interp.get_active_text()
                settings["size"] = combo_size.get_active_text()
                settings["hide_earlier"] = check_hide.get_active()
            if not generate:
                settings["use_selection"] = wants_selection
                settings["use_visible"] = check_visible.get_active()

            saved_names = {"size": "new_image_size", "ratio": "new_image_ratio"}
            saved = {**settings, **{saved_names.get(name, prefix + name): own_settings[name] for name in own_settings}}
            return {**own_settings, **self.finish_dialog(saved)}

        dialog.connect("response", on_response)
        # Closing the window is a response too, so don't let GTK destroy it on its own
        dialog.connect("delete-event", lambda *_args: True)
        dialog.show_all()

        # Restore cached dialog position
        cached_position = cached_config.get("dialog_position", None)
        if cached_position and len(cached_position) == 2:
            dialog.move(cached_position[0], cached_position[1])

        text_view_prompt.grab_focus()

        attempts = Attempts()
        result_count = 0
        while not closing:
            response = dialog.run()
            settings = get_settings()
            if response != Gtk.ResponseType.OK:
                break

            attempts.hide_earlier = settings.get("hide_earlier", True)
            canceled = False
            set_busy(True, "Waiting for Nano Banana...")
            start = time.monotonic()
            try:
                self.run_job(self.run_prompt, image, generate, {**settings, "attempts": attempts, "on_wait": on_wait})
                result_count += 1
                status = (f"Done in {time.monotonic() - start:.0f} s. "
                          "You can change the prompt and run it again.")
            except Canceled:
                status = "Canceled. Google may still charge for the request."
            except Exception as e:
                status = f"Error: {e}"
            set_busy(False, status)
            if not closing:
                text_view_prompt.grab_focus()

        dialog.destroy()
        if not generate and attempts.results:
            self.select_result(image, attempts)
        return result_count > 0

    def run_prompt(self, image, generate, settings):
        """Run an edit, or with generate create a picture. If image is None, it opens as a new image."""
        if not settings["api_key"]:
            raise Exception("No API key. Set it in Filters > Nano Banana > API Key.")
        if image is None:
            Gimp.Display.new(generate_image(settings))
            return
        check_image(image)
        if generate:
            generate_layer(image, settings)
            return

        selected = image.get_selected_layers()
        if not selected:
            raise Exception("Select a layer first")
        edit_layer(image, selected[0], settings)
        # GIMP selects the new layer. Go back, so that the next run edits the same layer again.
        selected = [layer for layer in selected if layer.is_valid()]
        if selected:
            image.set_selected_layers(selected)
        settings["attempts"].selected = selected

    @staticmethod
    def select_result(image, attempts):
        """Select the last result, unless the user has selected something else."""
        if not image.is_valid() or not attempts.results[-1].is_valid():
            return
        if [i.get_id() for i in image.get_selected_layers()] == [i.get_id() for i in attempts.selected]:
            image.set_selected_layers([attempts.results[-1]])
            Gimp.displays_flush()

    @staticmethod
    def run_job(job, *args):
        """Run a function that calls the API. Its settings changes and messages don't affect GIMP."""
        old_handler = Gimp.message_get_handler()
        Gimp.message_set_handler(Gimp.MessageHandlerType.CONSOLE)
        Gimp.context_push()
        try:
            return job(*args)
        finally:
            Gimp.context_pop()
            Gimp.message_set_handler(old_handler)
            # A dialog may stay open afterwards, so GIMP doesn't do these by itself yet
            Gimp.progress_end()
            Gimp.displays_flush()

    def run_key_setup(self, procedure, config, run_data):
        if config.get_property("run-mode") != Gimp.RunMode.INTERACTIVE:
            return procedure.new_return_values(
                Gimp.PDBStatusType.CALLING_ERROR,
                GLib.Error.new_literal(Gimp.PlugIn.error_quark(), "Interactive mode required", 0)
            )
        saved = self.show_key_dialog()
        return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS if saved else Gimp.PDBStatusType.CANCEL)

    def run(self, procedure, run_mode, image: Gimp.Image, drawables: list[Gimp.Drawable], config, run_data):
        if run_mode != Gimp.RunMode.INTERACTIVE:
            return procedure.new_return_values(
                Gimp.PDBStatusType.CALLING_ERROR,
                GLib.Error.new_literal(Gimp.PlugIn.error_quark(), "Interactive mode required", 0)
            )

        name = procedure.get_name()
        if not drawables and name != GENERATE_PROCEDURE:
            return procedure.new_return_values(
                Gimp.PDBStatusType.CALLING_ERROR,
                GLib.Error.new_literal(Gimp.PlugIn.error_quark(), "No selected layer", 0)
            )

        # First use: ask for the key before anything else
        if not self.get_api_key() and not self.show_key_dialog():
            return procedure.new_return_values(Gimp.PDBStatusType.CANCEL)

        warning = ""
        try:
            if name == GENERATE_PROCEDURE or name == EDIT_PROCEDURE:
                success = self.show_dialog(image, generate=name == GENERATE_PROCEDURE)
                return procedure.new_return_values(
                    Gimp.PDBStatusType.SUCCESS if success else Gimp.PDBStatusType.CANCEL)

            layer = image.get_selected_layers()[0]
            if name == SPLIT_PROCEDURE:
                success, settings = self.show_split_dialog()
            else:
                check_upscale(layer.get_width(), layer.get_height())
                success, settings = self.show_upscale_dialog(layer.get_width(), layer.get_height())
            if not success:
                return procedure.new_return_values(Gimp.PDBStatusType.CANCEL)
            if not settings["api_key"]:
                raise Exception("No API key. Set it in Filters > Nano Banana > API Key.")

            if name == SPLIT_PROCEDURE:
                _, warning = self.run_job(split_layer, image, layer, settings)
            else:
                Gimp.Display.new(self.run_job(upscale_layer, image, layer, settings))

        except Exception as e:
            return procedure.new_return_values(
                Gimp.PDBStatusType.EXECUTION_ERROR,
                GLib.Error.new_literal(Gimp.PlugIn.error_quark(), str(e), 0)
            )

        if warning:
            Gimp.message(warning)

        return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS)


Gimp.main(NanoBananaPlugin.__gtype__, sys.argv)
