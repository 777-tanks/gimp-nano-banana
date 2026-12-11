# Nano Banana for GIMP

A GIMP 3 plug-in for editing images with Google's Nano Banana models.

## Contents

- [Features](#features)
  - [Edit](#edit)
  - [Generate](#generate)
  - [Split into Layers](#split-into-layers)
  - [Upscale](#upscale)
- [Requirements](#requirements)
- [Installation](#installation)
- [API key](#api-key)
- [Good to know](#good-to-know)
- [License](#license)

## Features

Everything is under **Filters → Nano Banana**.

Edit and Generate stay open after a result, so you can change the prompt and run it again. Reference images can be added from files or pasted from the clipboard.

### Edit

Changes the selected layer from a text prompt, with optional reference images. The result is added as a new layer right above it.

- **Edit only inside the selection** leaves everything outside the selection unchanged. The result gets a layer mask, so you can adjust the edge afterwards.
- **Use all visible layers** sends everything you see instead of only the selected layer. The result is added on top of all layers.
- **Transparent background** lets the model create the transparency, for example to cut out an object. Nano Banana 3 only.
- **Hide earlier results** hides the previous attempts when you run it again. Untick it to keep them, for example to edit several areas one after another.

<img src="docs/edit.png" width="400" alt="Edit dialog with model, output size, selection, visible layers and transparency options, a prompt and a pasted reference image">

### Generate

Creates a picture from a text prompt, with optional reference images, and adds it as a new layer that covers the image. It can have a transparent background too.

If no image is open, you choose the aspect ratio and size, and the result opens as a new image.

<img src="docs/generate.png" width="400" alt="Generate dialog with model, output size, transparency option, a prompt and reference images">

### Split into Layers

Splits the layer into a filled-in background and 2 to 5 elements that you name. Uses Nano Banana 3.

<img src="docs/split.png" width="400" alt="Split into Layers dialog with a list of three elements to separate, and buttons to add and remove them">

### Upscale

Enlarges the layer, up to 8K, and opens the result as a new image. Uses Nano Banana 3.

<img src="docs/upscale.png" width="320" alt="Upscale dialog with the current layer size and how much to enlarge it">

## Requirements

- GIMP 3 with Python support.
- A [Gemini API key](https://aistudio.google.com/apikey) with billing enabled. These models have no free tier, so Google charges for every image. See the [prices](https://ai.google.dev/gemini-api/docs/pricing).

There are no other dependencies.

So far, the plug-in has only been tested on Windows with GIMP 3.2.8.

## Installation

1. Download [gimp-nano-banana.zip](https://github.com/777-tanks/gimp-nano-banana/releases/latest/download/gimp-nano-banana.zip) from the latest release.
2. Extract it into your GIMP `plug-ins` folder, so that the script ends up at `plug-ins/gimp-nano-banana/gimp-nano-banana.py`. GIMP only finds the plug-in if its folder is named like the script.
3. Restart GIMP.

| System | `plug-ins` folder for GIMP 3.2 |
| --- | --- |
| Windows | `%APPDATA%\GIMP\3.2\plug-ins` |
| Linux | `~/.config/GIMP/3.2/plug-ins` |
| macOS | `~/Library/Application Support/GIMP/3.2/plug-ins` |

On Linux and macOS, `gimp-nano-banana.py` has to be executable. It already is in the ZIP, but some programs drop that when extracting.

To update, download the new ZIP and replace the old files. Your API key and settings are kept. The [releases page](https://github.com/777-tanks/gimp-nano-banana/releases) lists what changed in each version.

If you prefer git, run this in the `plug-ins` folder instead:

```
git clone https://github.com/777-tanks/gimp-nano-banana.git
```

## API key

The plug-in asks for a key the first time you use it. There are two ways to provide it:

- **Filters → Nano Banana → API Key...** saves it as plain text in `nano-banana/config.json` in your GIMP profile folder, which is outside this repository.
- The `GEMINI_API_KEY` environment variable is used when no key is saved.

## Good to know

- Edit sends the layer or all visible layers, or only the area around the selection, to Google together with the prompt and reference images. Generate sends only the prompt and reference images. Split into Layers sends the layer and the names of the elements, and Upscale sends only the layer.
- **Ctrl+Enter** in a text field starts the command.
- Pasted reference images are saved in `nano-banana/pasted` in your GIMP profile folder. Once removed from the dialog, they are deleted after a day, the next time you open it.
- **Output size: Auto** picks the smallest size that covers the edited area, up to 4K, or up to 2K when splitting into layers.
- When splitting, every layer is billed as a separate image.

## License

[MIT](LICENSE)
