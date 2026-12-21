// One template per image. Light and dark come from the same markup; only the tokens change.
import { icon } from "./icons.mjs";

const css = (rules) => `<style>${rules}</style>`;

// Where the device sits inside each render, in pixels of a file of the given width. Any resolution works.
const FRAMES = {
  hero: { width: 780, left: 122, top: 55, deviceHeight: 1580 },
  top: { width: 1000, left: 29, top: 27, deviceHeight: 873 },
  front: { width: 360, left: 17, top: 13, deviceHeight: 933 },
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
<div class="promise">See who rings, open the door,<br>let guests in. Local, live, no cloud.</div>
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
<div class="promise">Rings, door and guests.<br>Local, live, no cloud.</div>
<img class="device" src="${render(`intercom-hero-${theme}`)}">
${cards}`,
};

/* ---------- Feature tiles: 270 wide with the caption inside; the illustrations are drawn 420 x 278 ---------- */

const CAPTIONS = {
  ring: ["A doorbell per flat", "Only the flat<br>that was rung chimes."],
  door: ["Your door, live", "Unlock it and see<br>whether it is open."],
  camera: ["Live camera", "See the entrance and send<br>pictures to your phone."],
  homekit: ["Apple Home", "A real video doorbell with<br>recording and talkback."],
  visitors: ["PINs for guests", "A PIN or QR code<br>for just the right time."],
  modes: ["Lock rules", "Keep open, keep locked,<br>evacuation, lockdown."],
  setup: ["Set up in minutes", "Your console is found by itself.<br>Add one token, done."],
  performance: ["Light and fast", "Rings in under a second,<br>hardly any load."],
  local: ["All local", "No cloud between console<br>and Home Assistant."],
};
const feature = (name, art) => ({
  width: 270,
  height: 274,
  html: (context) => `<div class="feature">
<div class="art">${art(context)}</div>
<div class="caption"><b>${CAPTIONS[name][0]}</b>${CAPTIONS[name][1]}</div>
</div>`,
});

const ring = feature("ring", ({ render, theme }) => `
${css(`
.device { ${place("hero", 27, -211, 758)}; }
.note { right: 27px; top: 73px; width: 166px; height: 84px; padding: 0 20px 0 16px; display: flex; align-items: center; gap: 16px; font-size: 24px; font-weight: 600; }
`)}
<img class="device" src="${render(`intercom-hero-${theme}`)}">
<div class="card note"><span class="tile blue">${icon("bell-ring", 26)}</span>Flat 2</div>`);

const door = feature("door", () => `
${css(`
.leaf { left: 0; top: 0; }
.state { right: 27px; width: 200px; padding: 0 16px; height: 76px; display: flex; align-items: center; gap: 14px; font-size: 23px; font-weight: 600; }
.state:nth-of-type(1) { top: 55px; } .state:nth-of-type(2) { top: 147px; }
`)}
<svg class="lines leaf" width="420" height="280">
  <path d="M22 246H178"/>
  <path d="M48 246V38a4 4 0 0 1 4-4H150a4 4 0 0 1 4 4V246" fill="var(--blue-soft)"/>
  <path d="M48 36 112 21a4 4 0 0 1 5 4V259a4 4 0 0 1-5 4L48 246Z" fill="var(--surface)"/>
  <path d="M103 136v22" stroke="var(--blue)" stroke-width="4"/>
</svg>
<div class="card state"><span class="tile blue">${icon("lock-open", 24)}</span>Unlocked</div>
<div class="card state"><span class="tile">${icon("door", 24)}</span>Open</div>`);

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

const camera = feature("camera", ({ render, theme }) => `
${css(`
.device { ${place("top", 27, 41, 237)}; }
.view { right: 27px; top: 19px; width: 180px; height: 240px; overflow: hidden; }
.view svg { display: block; }
.live { left: 224px; top: 30px; height: 36px; padding: 0 14px 0 13px; border-radius: 18px; display: flex; align-items: center; gap: 8px; font-size: 20px; font-weight: 600; background: var(--surface); }
.live .dot { background: var(--red); }
`)}
<img class="device" src="${render(`intercom-top-${theme}`)}">
<div class="card view">${entrance}</div>
<div class="live"><span class="dot"></span>Live</div>`);

// A doorbell notification that pops out of a phone: picture, talk button and unlock button.
const homekit = feature("homekit", () => `
${css(`
.phone { left: 77px; top: 24px; width: 266px; height: 330px; border: 5px solid var(--line-strong); border-radius: 48px; background: var(--surface); }
.phone::after { content: ""; position: absolute; left: 96px; top: 13px; width: 64px; height: 17px; border-radius: 9px; background: var(--line-strong); }
.bell-note { left: 27px; right: 27px; top: 78px; height: 164px; border-radius: 28px; }
.bell-note > * { position: absolute; }
.photo { left: 14px; top: 14px; width: 128px; height: 132px; border-radius: 16px; overflow: hidden; }
.photo svg { position: absolute; left: -2px; top: -2px; width: 132px; height: 136px; }
.bell-note p { left: 160px; top: 20px; font-size: 21px; line-height: 27px; color: var(--text-2); }
.bell-note b { display: block; font-size: 24px; line-height: 31px; font-weight: 600; color: var(--text); }
.mic, .open { bottom: 16px; height: 50px; border-radius: 25px; display: grid; place-items: center; }
.mic { left: 160px; width: 50px; background: var(--panel-2); color: var(--text); }
.open { right: 16px; width: 126px; background: var(--fill); color: var(--on-fill); font-size: 21px; font-weight: 600; }
`)}
<div class="phone"></div>
<div class="card bell-note"><span class="photo">${entrance}</span><p><b>Flat 2</b>Doorbell</p>
  <span class="mic">${icon("mic", 24)}</span><span class="open">Unlock</span></div>`);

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

const visitors = feature("visitors", () => `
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

const modes = feature("modes", () => `
${css(`
.rules { left: 27px; top: 37px; width: 232px; padding: 8px; }
.rule { display: flex; align-items: center; gap: 11px; height: 62px; padding: 0 11px; border-radius: var(--r-s); font-size: 21px; white-space: nowrap; font-weight: 500; color: var(--text-2); }
.rule.on { background: var(--blue-soft); color: var(--blue); font-weight: 600; }
.mode { right: 27px; width: 120px; height: 94px; display: flex; align-items: center; justify-content: space-between; padding: 0 12px; }
.mode.a { top: 37px; } .mode.b { top: 147px; }
.mode .tile { width: 40px; height: 40px; } .mode .switch { width: 43px; height: 26px; } .mode .switch::after { width: 20px; height: 20px; }
`)}
<div class="card rules">
  <div class="rule on">${icon("schedule", 24)}Schedule</div>
  <div class="rule">${icon("lock-open", 24)}Keep unlocked</div>
  <div class="rule">${icon("lock", 24)}Keep locked</div>
</div>
<div class="card mode a"><span class="tile amber">${icon("exit", 26)}</span><span class="switch"></span></div>
<div class="card mode b"><span class="tile red">${icon("lockdown", 26)}</span><span class="switch"></span></div>`);

// A 19 inch console, reduced to a status light and a line.
const consoleBox = `<div class="card console"><i></i><u></u></div>`;

const setup = feature("setup", () => `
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

// A load gauge from 0 to 100 percent. The mark sits at 0.3 percent, to scale; the figures are in the strip below.
const performance = feature("performance", () => {
  const point = (share, radius) => {
    const angle = Math.PI * (1 - share);
    return `${(210 + radius * Math.cos(angle)).toFixed(2)} ${(205 - radius * Math.sin(angle)).toFixed(2)}`;
  };
  return `
${css(`
.gauge { left: 0; top: 0; --track: color-mix(in srgb, var(--blue) 18%, var(--panel-2)); }
.load { left: 0; right: 0; top: 138px; text-align: center; font-size: 21px; line-height: 26px; color: var(--text-2); }
.load b { display: block; font-size: 38px; line-height: 44px; font-weight: 600; letter-spacing: -.02em; color: var(--text); }
.scale { top: 222px; width: 80px; text-align: center; font-size: 20px; color: var(--text-2); }
`)}
<svg class="lines gauge" width="420" height="278">
  <path d="M${point(0, 140)}A140 140 0 0 1 ${point(1, 140)}" stroke="var(--track)" stroke-width="18"/>
  <circle cx="${point(0.003, 140).split(" ")[0]}" cy="${point(0.003, 140).split(" ")[1]}" r="12" fill="var(--blue)" stroke="var(--panel-2)" stroke-width="4"/>
</svg>
<div class="load"><b>Low</b>CPU load</div>
<div class="scale" style="left:30px">0</div><div class="scale" style="left:310px">100 %</div>`;
});

const local = feature("local", ({ render }) => `
${css(`
.device { ${place("front", 77, 98, 140)}; }
.console { left: 169px; top: 150px; }
.board { left: 282px; top: 141px; width: 62px; height: 54px; padding: 7px; display: grid; grid-template-columns: 1fr 1fr; gap: 5px; border-color: var(--line-strong); }
.board i { border-radius: 3px; background: var(--line-strong); }
.board i:first-child { background: var(--fill); }
.cloud { right: 24px; top: 24px; color: var(--text-3); }
`)}
<svg class="lines" width="418" height="278">
  <path d="M38 246V112a14 14 0 0 1 7-12L202 22a16 16 0 0 1 14 0L373 100a14 14 0 0 1 7 12V246a12 12 0 0 1-12 12H50a12 12 0 0 1-12-12Z" fill="var(--surface)"/>
  <path d="M126 168H169M241 168H282" stroke="var(--blue)"/>
</svg>
<img class="device" src="${render("intercom-front")}">
${consoleBox}
<div class="card board"><i></i><i></i><i></i><i></i></div>
<div class="cloud">${icon("cloud-off", 44)}</div>`);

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
  "feature-door": door,
  "feature-camera": camera,
  "feature-homekit": homekit,
  "feature-visitors": visitors,
  "feature-modes": modes,
  "feature-setup": setup,
  "feature-performance": performance,
  "feature-local": local,
  performance: strip,
};
