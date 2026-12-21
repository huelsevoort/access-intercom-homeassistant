// One template per image. Light and dark come from the same markup; only the tokens change.
import { icon } from "./icons.mjs";

const css = (rules) => `<style>${rules}</style>`;

// Where the device sits inside each render, in pixels of a file of the given width. Any resolution works.
const FRAMES = {
  hero: { width: 780, left: 122, top: 55, deviceHeight: 1580 },
  top: { width: 1000, left: 29, top: 27, deviceHeight: 873 },
};
/** CSS that puts the device's top left corner at x, y with the given device height. */
const place = (frame, x, y, height) => {
  const { width, left, top, deviceHeight } = FRAMES[frame];
  const scale = height / deviceHeight;
  return `left:${x - left * scale}px;top:${y - top * scale}px;width:${width * scale}px`;
};

/* ---------- Hero, 840 x 540, and the social preview, 1280 x 640 ---------- */

const title = `<div class="title">UniFi Access<br>Intercom<br><span>for Home Assistant</span></div>`;
const cards = `<div class="cards">
  <div class="card ring-card"><span class="tile blue">${icon("bell-ring", 24)}</span><p><b>Flat 2</b>Ring</p></div>
  <div class="card door-card"><div><span class="tile">${icon("lock", 24)}</span><p><b>Front door</b>Locked</p></div>
    <span class="button">Unlock</span></div>
</div>`;

// The bottom edge cuts the keypad between its second and third row; the cards start right of the call buttons.
const hero = {
  width: 840,
  height: 540,
  html: ({ render, theme }) => `
${css(`
.title { left: 43px; top: 150px; font-size: 46px; line-height: 50px; }
.promise { left: 44px; top: 318px; font-size: 20px; line-height: 29px; color: var(--text-2); }
.device { ${place("hero", 470, 41, 604)}; }
.cards { right: 43px; top: 162px; }
`)}
${title}
<div class="promise">A doorbell for every flat,<br>with HomeKit Secure Video.</div>
<img class="device" src="${render(`intercom-hero-${theme}`)}">
${cards}`,
};

const social = {
  width: 1280,
  height: 640,
  themes: ["light"],
  file: "social-preview.png",
  scale: 1,
  html: ({ render, theme }) => `
${css(`
.title { left: 77px; top: 150px; font-size: 76px; line-height: 84px; }
.promise { left: 80px; top: 432px; font-size: 30px; line-height: 42px; color: var(--text-2); }
.device { ${place("hero", 806, 52, 716)}; }
.cards { right: ${80 / 1.22}px; top: ${206 / 1.22}px; zoom: 1.22; }
`)}
${title}
<div class="promise">A doorbell for every flat,<br>with HomeKit Secure Video.</div>
<img class="device" src="${render(`intercom-hero-${theme}`)}">
${cards}`,
};

/* ---------- Feature tiles: 270 wide with the caption inside; the illustrations are drawn 420 x 278 ---------- */

const CAPTIONS = {
  ring: [
    "Every Ring, for every flat",
    "Each name on the Intercom gets its own doorbell. Rings that only go to an indoor screen count too, and you see whether someone answered.",
  ],
  homekit: [
    "HomeKit Secure Video",
    "Records visitors in iCloud and rings on iPhone, Apple Watch, HomePod and Apple TV. Talk to them and unlock the door, without HomeKit Bridge or Scrypted.",
  ],
  door: [
    "Control of the door",
    "Unlock it from a notification, keep it open for 30 minutes or locked overnight. An event tells you whether a PIN, Touch Pass or the app opened it.",
  ],
  visitors: [
    "Codes for guests",
    "An automation creates a PIN or QR code with a start and an end, and sends it to your phone.",
  ],
  camera: [
    "More from the camera",
    "Motion detection, which UniFi Protect does not offer for the Intercom, and a brighter picture at night in Apple Home.",
  ],
  setup: ["Super simple to set up", "Home Assistant finds your console, and you paste one API token."],
};
/** One tile; both rows of the page have tiles of one height, set by the longest caption in lines. */
const feature = (name, lines, art) => ({
  width: 270,
  height: 233 + 19 * lines,
  html: (context) => `<div class="feature" style="height:${227 + 19 * lines}px">
<div class="art">${art(context)}</div>
<div class="caption"><b>${CAPTIONS[name][0]}</b>${CAPTIONS[name][1]}</div>
</div>`,
});

const ring = feature("ring", 5, ({ render, theme }) => `
${css(`
.device { ${place("hero", 27, -211, 758)}; }
.note { right: 27px; width: 190px; height: 84px; padding: 0 16px; display: flex; align-items: center; gap: 14px; font-size: 20px; line-height: 25px; color: var(--text-2); }
.note b { display: block; font-size: 23px; line-height: 28px; font-weight: 600; color: var(--text); }
`)}
<img class="device" src="${render(`intercom-hero-${theme}`)}">
<div class="card note" style="top:43px"><span class="tile blue">${icon("bell-ring", 26)}</span><p><b>Flat 2</b>Answered</p></div>
<div class="card note" style="top:147px"><span class="tile">${icon("phone-missed", 24)}</span><p><b>Flat 3</b>Missed</p></div>`);

// The entrance as the Intercom's camera sees it; the same scene as on the 3D Intercom Viewer, in portrait.
const entrance = `<svg width="100%" height="100%" viewBox="0 0 360 480" preserveAspectRatio="xMidYMid slice">
  <path d="M0 0H360V480H0Z" fill="#9DB4CB"/>
  <circle cx="284" cy="92" r="24" fill="#F3E3C4"/>
  <path d="M0 176l52-34 46 24 58-52 74 54 48-28 82 44v90H0z" fill="#7F99B3"/>
  <path d="M0 204c16-16 34-15 46-3 14-15 34-14 44 0 9-9 20-8 28 3v62H0zM242 206c14-16 32-15 44-3 14-15 32-13 42 1 10-10 22-10 32 0v62H242z" fill="#557868"/>
  <path d="M0 220h118v50H0zM242 220h118v50H242z" fill="#48685A"/>
  <path d="M0 262h360v218H0z" fill="#6C8C6B"/>
  <path d="M133 262h94l118 218H15z" fill="#C9CDD2"/>
  <path d="M125 277h110M114 298h132M98 328h164M75 370h210M43 428h274M180 262v218" stroke="#AEB4BB" stroke-width="2.5"/>
  <path d="M106 162h22v106h-22zM232 162h22v106h-22z" fill="#E7E3DA"/>
  <path d="M119 162h9v106h-9zM245 162h9v106h-9z" fill="#CFC9BC"/>
  <path d="M100 153h34v11h-34zM226 153h34v11h-34z" fill="#58606A"/>
  <path d="M138 190v72M152 190v72M166 190v72M180 190v72M194 190v72M208 190v72M222 190v72M128 197h104M128 251h104" stroke="#3E454D" stroke-width="4"/>
  <path d="M18 398c-18-42 8-80 27-85 20 8 43 50 23 88zM295 398c-18-42 8-80 27-85 20 8 43 50 23 88z" fill="#3F5F50"/>
  <path d="M19 392h50l-8 56H27zM296 392h50l-8 56h-34z" fill="#B0714F"/>
</svg>`;

// Somebody on the path to the door.
const visitor = `<g fill="#2F3A4A"><circle cx="180" cy="236" r="21"/><path d="M146 338v-40a34 34 0 0 1 68 0v40l-9 4v62h-20v-50h-10v50h-20v-62z"/></g>`;
const visited = entrance.replace("</svg>", `${visitor}</svg>`);

// A recording in the Home app: the clip, the timeline with the Ring in it, and the devices that ring.
const homekit = feature("homekit", 5, () => `
${css(`
.clip { left: 27px; top: 24px; width: 262px; height: 230px; overflow: hidden; }
.clip > * { position: absolute; }
.video { left: 0; top: 0; width: 100%; height: 160px; overflow: hidden; }
.video svg { position: absolute; left: 0; top: -100px; width: 100%; height: 349px; }
.rec { left: 13px; top: 13px; height: 34px; padding: 0 13px 0 12px; border-radius: 17px; display: flex; align-items: center; gap: 8px; font-size: 19px; font-weight: 600; background: var(--surface); }
.rec .dot { background: var(--red); }
.time { left: 16px; right: 16px; bottom: 26px; height: 16px; border-radius: 8px; background: var(--line); }
.time i { position: absolute; top: 0; height: 100%; border-radius: 8px; background: var(--blue); }
.time u { position: absolute; left: 158px; top: -8px; width: 5px; height: 32px; border-radius: 3px; background: var(--text); }
.time .bell { position: absolute; left: 92px; top: -11px; width: 38px; height: 38px; border-radius: 50%; display: grid; place-items: center; border: 4px solid var(--surface); background: var(--fill); color: var(--on-fill); }
.on { right: 27px; width: 84px; height: 66px; display: grid; place-items: center; color: var(--text); }
`)}
<div class="card clip"><div class="video">${visited}</div><div class="rec"><span class="dot"></span>Recording</div>
  <div class="time"><i style="left:0;width:36px"></i><i style="left:84px;right:0"></i><u></u><span class="bell">${icon("bell-ring", 18)}</span></div></div>
<div class="card on" style="top:24px">${icon("watch", 40)}</div>
<div class="card on" style="top:106px">${icon("homepod", 38)}</div>
<div class="card on" style="top:188px">${icon("tv", 40)}</div>`);

const door = feature("door", 5, () => `
${css(`
.leaf { left: 0; top: 0; }
.state { right: 27px; width: 218px; height: 84px; padding: 0 16px; display: flex; align-items: center; gap: 12px; font-size: 20px; line-height: 25px; white-space: nowrap; color: var(--text-2); }
.state b { display: block; font-size: 23px; line-height: 28px; font-weight: 600; color: var(--text); }
`)}
<svg class="lines leaf" width="420" height="280">
  <path d="M22 246H168"/>
  <path d="M48 246V38a4 4 0 0 1 4-4H150a4 4 0 0 1 4 4V246" fill="var(--blue-soft)"/>
  <path d="M48 36 112 21a4 4 0 0 1 5 4V259a4 4 0 0 1-5 4L48 246Z" fill="var(--surface)"/>
  <path d="M103 136v22" stroke="var(--blue)" stroke-width="4"/>
</svg>
<div class="card state" style="top:43px"><span class="tile blue">${icon("lock-open", 24)}</span><p><b>Unlocked</b>30 minutes</p></div>
<div class="card state" style="top:147px"><span class="tile">${icon("touch", 26)}</span><p><b>Touch Pass</b>Granted</p></div>`);

// One picture, half as the Intercom sends it at night and half with the night picture on, with a motion frame.
const camera = feature("camera", 4, ({ render, theme }) => `
${css(`
.device { ${place("top", 27, 41, 237)}; }
.view { right: 27px; top: 19px; width: 200px; height: 240px; overflow: hidden; }
.view > * { position: absolute; }
.view svg { left: 0; top: 0; width: 200px; height: 267px; }
.night { inset: 0; filter: saturate(.3) brightness(.92); }
.dark { left: 0; top: 0; bottom: 0; width: 50%; background: rgba(5, 8, 12, .86); border-right: 3px solid #fff; }
.motion { left: 62px; top: 104px; width: 76px; height: 132px; border: 4px solid var(--fill); border-radius: 8px; }
.view .moon { left: 11px; top: 11px; width: 40px; height: 40px; border-radius: 50%; display: grid; place-items: center; background: var(--surface); color: var(--text); }
.view .moon svg { position: static; width: 24px; height: 24px; }
`)}
<img class="device" src="${render(`intercom-top-${theme}`)}">
<div class="card view"><div class="night">${visited}</div><div class="dark"></div><div class="motion"></div><span class="moon">${icon("moon", 24)}</span></div>`);

// QR code of the text "ALEX GUEST".
const QR = [
  "111111100001101111111", "100000101011101000001", "101110101001101011101", "101110101111101011101",
  "101110101011001011101", "100000101110001000001", "111111101010101111111", "000000000011100000000",
  "001001111100010111110", "111110011010110001011", "010001101110110110101", "100010001010001100010",
  "011001100010010101000", "000000001110010001110", "111111101000111110011", "100000101001001100110",
  "101110100011010010101", "101110100001101010100", "101110101100010100111", "100000100111111010001",
  "111111100101101101011",
];
const qr = (size) => `<svg width="${size}" height="${size}" viewBox="0 0 21 21" shape-rendering="crispEdges"><path fill="var(--text)" d="${QR.map(
  (row, y) => [...row].map((bit, x) => (bit === "1" ? `M${x} ${y}h1v1h-1z` : "")).join(""),
).join("")}"/></svg>`;

const visitors = feature("visitors", 4, () => `
${css(`
.pass { left: 27px; top: 46px; width: 186px; height: 186px; display: grid; place-items: center; }
.pin { right: 27px; top: 46px; width: 162px; height: 85px; display: flex; align-items: center; justify-content: space-between; padding: 0 22px; font-size: 32px; font-weight: 600; }
.window { right: 27px; top: 147px; width: 162px; height: 85px; padding: 0 20px; display: grid; align-content: center; gap: 11px; font-size: 23px; font-weight: 600; }
.week { display: flex; gap: 5px; }
.week i { height: 8px; width: 12px; border-radius: 4px; background: var(--line); }
.week i:last-child { flex: 1; background: var(--blue); }
`)}
<div class="card pass">${qr(147)}</div>
<div class="card pin"><span>4</span><span>8</span><span>2</span><span>7</span></div>
<div class="card window">Fri – Sun<div class="week"><i></i><i></i><i></i><i></i><i></i></div></div>`);

// A 19 inch console, reduced to a status light and a line.
const consoleBox = `<div class="card console"><i></i><u></u></div>`;

const setup = feature("setup", 4, () => `
${css(`
.found, .token { left: 27px; right: 27px; height: 88px; display: flex; align-items: center; }
.found { top: 43px; padding: 0 20px 0 18px; gap: 18px; font-size: 21px; line-height: 27px; color: var(--text-2); }
.found b { display: block; font-size: 23px; line-height: 29px; font-weight: 600; color: var(--text); }
.found .check { margin-left: auto; }
.found .console { box-shadow: none; }
.token { top: 147px; padding: 0 20px; border: 3.2px solid var(--blue); font-size: 23px; font-weight: 600; justify-content: space-between; }
.dots { display: flex; align-items: center; gap: 8px; }
.dots i { width: 10px; height: 10px; border-radius: 50%; background: var(--text); }
.dots u { width: 3px; height: 32px; margin-left: 2px; background: var(--blue); }
`)}
<div class="card found">${consoleBox}<p><b>Console found</b>192.168.1.1</p><span class="check">${icon("check", 24)}</span></div>
<div class="card token">API token<span class="dots">${"<i></i>".repeat(8)}<u></u></span></div>`);

/* ---------- Performance strip, 840 x 262 ---------- */

// Numbers and conditions: docs/how-it-works.md, "Performance". The bar is the value before, the blue part the value now, to scale.
const bar = (now, before, label) =>
  `<div class="bar"><i style="width:${((100 * now) / before).toFixed(2)}%"></i></div><small>Before: ${label}</small>`;
const strip = {
  width: 840,
  height: 262,
  html: () => `
${css(`
.canvas.performance { background: var(--surface); }
.stats { left: 0; right: 0; top: 0; height: 208px; display: grid; grid-template-columns: repeat(4, 1fr); }
.stat { padding: 28px 24px 0; font-size: 17px; line-height: 23px; color: var(--text-2); }
.stat + .stat { border-left: 1px solid var(--line); }
.stat b { display: block; margin-bottom: 10px; font-size: 40px; line-height: 44px; font-weight: 600; letter-spacing: -.025em; color: var(--text); }
.bar { height: 8px; margin-top: 17px; border-radius: 4px; background: var(--line); overflow: hidden; }
.bar i { display: block; height: 100%; min-width: 3px; background: var(--blue); }
.stat small { display: block; margin-top: 7px; font-size: 15px; line-height: 20px; }
.stat .state { display: flex; align-items: center; gap: 8px; margin-top: 32px; }
.note { left: 0; right: 0; bottom: 0; height: 52px; padding: 0 24px; display: flex; align-items: center; border-top: 1px solid var(--line); background: var(--panel-2); font-size: 15px; color: var(--text-2); }
`)}
<div class="stats">
  <div class="stat"><b>&lt; 1 s</b>from Ring to<br>Home Assistant<small class="state"><span class="dot"></span>On a real console</small></div>
  <div class="stat"><b>0.3 %</b>of one CPU core for<br>the video buffer${bar(0.3, 0.8, "0.8 %")}</div>
  <div class="stat"><b>155 KB</b>read for<br>each snapshot${bar(155, 8300, "8.3 MB")}</div>
  <div class="stat"><b>0</b>re-encoding of<br>the camera video<small class="state"><span class="dot"></span>Passed through</small></div>
</div>
<div class="note">Measured with a 6.8 Mbps test stream in a cloud container, not on a Raspberry Pi. CPU without FFmpeg.</div>`,
};

export const images = {
  hero,
  "social-preview": social,
  "feature-ring": ring,
  "feature-homekit": homekit,
  "feature-door": door,
  "feature-visitors": visitors,
  "feature-camera": camera,
  "feature-setup": setup,
  performance: strip,
};
