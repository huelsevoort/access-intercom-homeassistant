// Builds every image of this folder:
//   node docs/assets/src/design/build.mjs --renders <folder with the 3D renders>
// Options: --out <folder> (default docs/assets), --only <name,name>, --png <folder> (keep the raw screenshots)
// Needs Node, Playwright with Chromium, Python with Pillow and the Inter font.
import { execFileSync } from "node:child_process";
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { parseArgs } from "node:util";

import { images } from "./templates.mjs";

const { chromium } = createRequire(import.meta.url)("playwright");
const here = path.dirname(fileURLToPath(import.meta.url));
const { values: options } = parseArgs({
  options: {
    renders: { type: "string" },
    out: { type: "string", default: path.resolve(here, "../..") },
    only: { type: "string" },
    png: { type: "string" },
  },
});
if (!options.renders || !existsSync(options.renders)) {
  console.error("Pass the folder with the 3D renders: --renders <folder>");
  process.exit(1);
}

const only = options.only?.split(",");
const work = mkdtempSync(path.join(tmpdir(), "design-"));
mkdirSync(options.out, { recursive: true });
if (options.png) mkdirSync(options.png, { recursive: true });

const render = (name) => pathToFileURL(path.resolve(options.renders, `${name}.png`)).href;
const styles = pathToFileURL(path.join(here, "styles.css")).href;
const jobs = [];
const browser = await chromium.launch();
for (const [name, image] of Object.entries(images)) {
  if (only && !only.includes(name)) continue;
  const scale = image.scale ?? 2;
  const page = await browser.newPage({
    viewport: { width: image.width, height: image.height },
    deviceScaleFactor: scale,
  });
  for (const theme of image.themes ?? ["light", "dark"]) {
    const file = image.file ?? `${name}-${theme}.webp`;
    const html = path.join(work, `${file}.html`);
    writeFileSync(
      html,
      `<!doctype html><html data-theme="${theme}"><meta charset="utf-8"><link rel="stylesheet" href="${styles}">
<body><div class="canvas ${name}" style="width:${image.width}px;height:${image.height}px">${image.html({ theme, render })}</div>`,
    );
    await page.goto(pathToFileURL(html).href, { waitUntil: "load" });
    await page.evaluate(() => document.fonts.ready);
    const shot = path.join(work, `${file}.png`);
    await page.screenshot({ path: shot, omitBackground: true });
    if (options.png) copyFileSync(shot, path.join(options.png, `${path.parse(file).name}.png`));
    jobs.push(shot, path.join(options.out, file));
  }
  await page.close();
}
await browser.close();
execFileSync("python3", [path.join(here, "encode.py"), ...jobs], { stdio: "inherit" });
rmSync(work, { recursive: true });
console.log(`${jobs.length / 2} images written to ${options.out}`);
