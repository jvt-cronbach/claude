// Page cost of the recording state (main window and recording indicator) in Chromium, the engine of
// WebView2. Usage: node perf.js <base-url> <fixtures.json> <seconds> [push-hz]
// The Python side is played by the page itself: "state" events at <push-hz> (default 4, what the app
// pushes while the main window is visible) with changing levels and a running clock.
// Prints one JSON line {main: {...}, main_hidden: {...}, indicator: {...}}: CPU time of the page
// (CDP Performance.getMetrics TaskDuration), layouts, style recalcs, running CSS animations.
const { chromium } = require("playwright");
const fs = require("fs");
const path = require("path");

const [BASE, FIXFILE, SECONDS = "20", HZ = "4"] = process.argv.slice(2);
const FIX = fs.readFileSync(FIXFILE, "utf8");
const FAKE = path.join(__dirname, "fake_bridge.js");
const secs = Number(SECONDS), hz = Number(HZ);

async function metrics(cdp) {
  const { metrics } = await cdp.send("Performance.getMetrics");
  const m = {}; for (const x of metrics) m[x.name] = x.value; return m;
}
async function measure(p, cdp, hidden) {
  if (hidden) {
    await p.evaluate(() => {
      Object.defineProperty(document, "hidden", { configurable: true, get: () => true });
      Object.defineProperty(document, "visibilityState", { configurable: true, get: () => "hidden" });
      document.dispatchEvent(new Event("visibilitychange"));
    });
  }
  await p.waitForTimeout(300);
  const a = await metrics(cdp);
  await p.waitForTimeout(secs * 1000);
  const b = await metrics(cdp);
  const anim = await p.evaluate(() => document.getAnimations().filter(x => x.playState === "running" && x.effect && x.effect.getTiming().iterations === Infinity).length);
  const timers = await p.evaluate(() => window.__activeIntervals ? window.__activeIntervals() : -1);
  return { seconds: secs, task_ms: Math.round((b.TaskDuration - a.TaskDuration) * 1000), script_ms: Math.round((b.ScriptDuration - a.ScriptDuration) * 1000),
    layouts: b.LayoutCount - a.LayoutCount, style_recalcs: b.RecalcStyleCount - a.RecalcStyleCount, infinite_animations: anim, page_intervals: timers };
}
// counts setInterval timers the page itself keeps (the test's own pushing timer is not counted)
const TIMERS = `(() => { const live = new Set(); const si = window.setInterval, ci = window.clearInterval;
  window.setInterval = (f, ms, ...a) => { const id = si(f, ms, ...a); if (!window.__ownTimer) live.add(id); return id; };
  window.clearInterval = id => { live.delete(id); return ci(id); };
  window.__activeIntervals = () => live.size; })();`;
const PUSH = `window.__push = (hz) => { let t = 0; window.__ownTimer = true; window.__pushTimer = setInterval(() => { t += 1 / hz;
  const st = window.__state(); st.recording = { on: true, title: "Jour fixe", elapsed: t, id: "new", levels: { mic: Math.random(), remote: Math.random() } };
  st.autostop = { status: "Anruf-App erkannt: ms-teams.exe, Stille 10 min", message: "", view: null };
  st.route = { line: "Mikrofon: Headset (BT) · Gegenseite: Kopfhörer (BT) (Teams gibt hier aus)", alert: null, switches: 0 };
  window.cr.emit("state", JSON.parse(JSON.stringify(st))); }, 1000 / hz); window.__ownTimer = false; };`;

(async () => {
  const browser = await chromium.launch();
  const out = {};
  for (const hidden of [false, true]) {
    const ctx = await browser.newContext({ viewport: { width: 1366, height: 768 }, reducedMotion: "no-preference" });
    const p = await ctx.newPage();
    await p.addInitScript({ content: `window.__FIX = ${FIX}; window.__MODE = "ask"; window.__ROUTE = "home"; window.__THEME = "light"; ${TIMERS}` });
    await p.addInitScript({ path: FAKE });
    await p.goto(`${BASE}?theme=light`);
    await p.waitForSelector("#main h1");
    await p.evaluate(PUSH);
    await p.evaluate(hz => window.__push(hz), hz);
    await p.waitForSelector(".hero.recording");
    const cdp = await ctx.newCDPSession(p);
    await cdp.send("Performance.enable");
    out[hidden ? "main_hidden" : "main"] = await measure(p, cdp, hidden);
    await ctx.close();
  }
  { // the indicator window (always on top while recording, 1 Hz is all it needs: it has no level meters)
    const ctx = await browser.newContext({ viewport: { width: 380, height: 64 }, reducedMotion: "no-preference" });
    const p = await ctx.newPage();
    await p.addInitScript({ content: `${TIMERS} window.__st = { recording: { on: true, title: "Jour fixe", elapsed: 1, id: "new", levels: { mic: .5, remote: .2 } }, autostop: { status: "", message: "", view: null }, route: {} };
      window.__calls = []; window.pywebview = { __fake: true, api: { ready: () => Promise.resolve({ state: window.__st, toast: {}, theme: "light", visible: true }),
        state: () => { window.__calls.push("state"); return Promise.resolve(window.__st); }, log_js_error: () => Promise.resolve(true) } };
      window.__state = () => window.__st;` });
    await p.goto(BASE.replace("index.html", "indicator.html"));
    await p.waitForTimeout(300);
    await p.evaluate(PUSH);
    await p.evaluate(hz => window.__push(hz), hz);
    const cdp = await ctx.newCDPSession(p);
    await cdp.send("Performance.enable");
    const before = await p.evaluate(() => window.__calls.length);
    out.indicator = await measure(p, cdp, false);
    out.indicator.state_polls = (await p.evaluate(() => window.__calls.length)) - before;
    await ctx.close();
  }
  await browser.close();
  console.log(JSON.stringify(out));
})().catch(e => { console.log(JSON.stringify({ error: String(e && e.stack || e) })); process.exit(1); });
