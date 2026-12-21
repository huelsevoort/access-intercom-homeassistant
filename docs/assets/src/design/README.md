# Hero, tiles and performance strip

These files make `hero-*`, `social-preview.png`, `feature-*` and `performance-*` in `docs/assets`.

```bash
node docs/assets/src/design/build.mjs --renders <folder with the device renders>
```

You need Node with Playwright and Chromium, Python with Pillow, and the Inter font.
Use `--only hero,feature-ring` to build only some images and `--out <folder>` to try them somewhere else.

The renders of the Intercom are not in this repository, and neither is the 3D model they were made from. Pass them with `--renders`:

- `intercom-hero-light.png`, `intercom-hero-dark.png`: three-quarter view
- `intercom-top-light.png`, `intercom-top-dark.png`: close-up of the top
- `intercom-front.png`: straight front

They are PNG files with a transparent background, in any resolution. If the framing changes, measure the device again and update `FRAMES` in `templates.mjs`.

- `templates.mjs`: one template per image, with all texts
- `styles.css`: colours for light and dark, and shared parts
- `icons.mjs`: icons from [Lucide](https://lucide.dev), licence in `icons-LICENSE.txt`
- `encode.py`: writes the WebP and PNG files
