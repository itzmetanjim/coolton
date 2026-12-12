---
name: emoji-editing
description: 'Making, editing or remixing a Slack emoji or small image (recolouring, adding or removing parts, removing a background, combining two emoji, animating, resizing, "make this emoji but Y"). Use before touching any emoji image, so the result is built from the real source and comes out the right size and format for Slack.'
---

# Emoji and image editing

People notice when an "edited" emoji is a redrawn lookalike. Start from the real pixels,
change only what was asked, check the result by looking at it, then upload it.

## 1. Get the real source

- A custom emoji in this workspace: `get_emoji_image_tool(name)` saves its own image to
  `/home/user/emoji/<name>.<ext>` (aliases followed).
- An image someone posted: `download_attachments_to_sandbox` (this message's files) or
  `get_slack_file_tool` (a file id or link).
- A standard emoji (:tada:, :fire:): get it from an open emoji set rather than drawing it,
  e.g. Twemoji's SVG:
  `curl -sLo tada.svg https://cdn.jsdelivr.net/gh/jdecked/twemoji@latest/assets/svg/1f389.svg`
  (the file name is the emoji's code point in hex), then
  `magick -background none -density 512 tada.svg -resize 512x512 tada.png`.
- Only draw from scratch when nothing exists to start from, and say so.

## 2. Look before you edit

```bash
magick identify /home/user/emoji/x.gif | head -3   # size, and one line per frame
magick identify /home/user/emoji/x.gif | wc -l     # frame count
```

Then look at it with `see_image_from_sandbox` so you know what you're changing.

## 3. Edit (ImageMagick, Pillow, rembg, gifsicle and ffmpeg are installed)

- **Background removal** (a photo or a logo on a solid colour): `python3 -c 'from rembg import remove, new_session; from PIL import Image; remove(Image.open("in.png"), session=new_session("u2net")).save("out.png")'`. Always name the `u2net` model: it's already in the sandbox, and rembg's default downloads a 1 GB model that runs the sandbox out of memory.
  For a flat background, `magick in.png -fuzz 8% -transparent white out.png` is cleaner.
- **Recolour:** `magick in.png -modulate 100,100,<hue> out.png` shifts hue (100 = none);
  `-fill '#ff3366' -colorize 60%` tints. Keep the alpha channel (`-channel RGB`).
- **Combine / overlay:** `magick base.png overlay.png -gravity southeast -geometry +0+0 -composite out.png`.
  Resize the overlay first so it sits in proportion.
- **Text:** `magick in.png -gravity south -font DejaVu-Sans-Bold -pointsize 28 -fill white -stroke black -strokewidth 2 -annotate +0+4 'text' out.png`.
- **Animated GIFs:** edit every frame, not just the first:
  `magick in.gif -coalesce <edits> -layers Optimize out.gif`.
  New animation from frames: `magick -delay 6 -loop 0 -dispose previous frame*.png out.gif`
  (delay is in 1/100 s; 4 to 8 looks smooth).
- **Pillow** for anything per-pixel or programmatic (a spin, a shake, a squish loop).

## 4. Export for Slack

- Square canvas, transparent background, the subject filling most of it:
  `magick out.png -trim -resize 512x512 -gravity center -background none -extent 512x512 final.png`.
- Slack shows emoji at 128 px: check it still reads at that size
  (`magick final.png -resize 128x128 check.png`, then look at `check.png`).
- Under 128 KB for a static image; a GIF can be bigger but keep it small:
  `gifsicle -O3 --lossy=40 --colors 128 out.gif -o final.gif`, and drop frames or size if
  it's still heavy.

## 5. Check, then upload

Look at the final image with `see_image_from_sandbox`. If it doesn't match what was asked,
fix it before uploading. Then `upload_emoji_tool(name, path=...)` with a lowercase name
(letters, numbers, `-`, `_`) that isn't taken (`get_emoji_image_tool` says if one exists),
and post the result with `upload_file_from_sandbox` so they can see it too.
