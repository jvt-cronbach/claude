// End-to-end tests of the real frontend (src/callrec/ui/web) in Chromium against the fake bridge.
// Usage: node e2e.js <base-url> <fixtures.json> <screenshot-dir|-> [scenario,...]
// Prints one JSON line {results: [{name, ok, errors[]}]}; the pytest wrapper asserts on it.
const { chromium } = require("playwright");
const fs = require("fs");
const path = require("path");

const [BASE, FIXFILE, SHOTS, ONLY] = process.argv.slice(2);
const FIX = fs.readFileSync(FIXFILE, "utf8");
const FAKE = path.join(__dirname, "fake_bridge.js");
const results = [];

async function page(browser, { w = 1366, h = 768, zoom = 1, theme = "light", mode = "ask", route = "home", extra = "" } = {}) {
  const ctx = await browser.newContext({ viewport: { width: Math.round(w / zoom), height: Math.round(h / zoom) }, deviceScaleFactor: zoom, colorScheme: theme, reducedMotion: "reduce" });
  const p = await ctx.newPage();
  p.__errors = [];
  p.on("pageerror", e => p.__errors.push(`pageerror: ${e.message}`));
  p.on("console", m => { if (m.type() === "error") p.__errors.push(`console: ${m.text()}`); });
  await p.addInitScript({ content: `window.__FIX = ${FIX}; window.__MODE = ${JSON.stringify(mode)}; window.__ROUTE = ${JSON.stringify(route)}; window.__THEME = ${JSON.stringify(theme)}; ${extra}` });
  await p.addInitScript({ path: FAKE });
  await p.goto(`${BASE}?theme=${theme}`);
  await p.waitForSelector("#main h1");
  await p.waitForTimeout(250);
  return p;
}
async function scenario(name, fn) {
  if (ONLY && !ONLY.split(",").includes(name)) return;
  const errors = [];
  const check = (cond, msg) => { if (!cond) errors.push(msg); };
  try { await fn(check); } catch (e) { errors.push(`exception: ${e.message}`); }
  results.push({ name, ok: errors.length === 0, errors });
}
const shot = async (p, name) => { if (SHOTS && SHOTS !== "-") await p.screenshot({ path: path.join(SHOTS, `${name}.png`) }); };
const calls = p => p.evaluate(() => window.__calls);
const answers = p => p.evaluate(() => window.__answers);
async function overflow(p) {
  return p.evaluate(() => {
    const out = [];
    const de = document.documentElement;
    if (de.scrollWidth > de.clientWidth + 1) out.push(`page ${de.scrollWidth}>${de.clientWidth}`);
    for (const el of document.querySelectorAll("#main *, #overlay *, #topbar *, #recbar *")) {
      if (["svg", "use", "path", "circle", "rect"].includes(el.tagName.toLowerCase())) continue;
      const cs = getComputedStyle(el);
      // .pipe-step: its connector line (::after) reaches into the gap on purpose
      if (cs.overflowX !== "visible" || el.closest(".ellipsis") || el.clientWidth === 0 || el.classList.contains("pipe-step")) continue;
      if (el.scrollWidth > el.clientWidth + 2) out.push(`${el.tagName}.${String(el.className).slice(0, 40)} "${(el.textContent || "").trim().slice(0, 30)}" ${el.scrollWidth}>${el.clientWidth}`);
    }
    for (const el of document.querySelectorAll(".modal")) { const r = el.getBoundingClientRect(); if (r.right > innerWidth + 1 || r.left < -1) out.push(`modal outside ${r.left}-${r.right}`); }
    return out.slice(0, 6);
  });
}

(async () => {
  const browser = await chromium.launch();

  await scenario("start_ask_record_stop_postcall_progress", async check => {
    const p = await page(browser, { mode: "ask" });
    await p.click(".hero [data-act=start]");
    await p.waitForSelector(".modal[role=dialog]");
    check(await p.$("#st-check") === null, "Modus ask: kein Häkchen im Startdialog");
    const go = await p.$("#st-go");
    check(go && !(await go.isDisabled()), "Modus ask: „Aufnehmen“ sofort aktiv");
    check((await go.textContent()).includes("Aufnehmen"), "Knopf heißt „Aufnehmen“");
    const stmt = await p.textContent("#st-statement");
    const fix = JSON.parse(FIX);
    check(stmt.trim() === fix.start_ask.statement, "Hinweistext = reminder_statement (exakt)");
    check((await p.textContent(".modal-foot")).includes("Nicht aufnehmen"), "„Nicht aufnehmen“ vorhanden");
    await shot(p, "consent_ask_1366x768_light");
    await p.fill("#st-title", "Jour fixe <b>Test</b>");
    await p.click("#st-go");
    await p.waitForSelector(".hero.recording");
    const a = (await answers(p)).find(x => x.result && x.result.action);
    check(a && a.result.action === "start" && a.result.title === "Jour fixe <b>Test</b>", "Antwort start mit Titel");
    check(await p.$("#overlay .modal") === null, "Dialog geschlossen");
    await p.waitForTimeout(700);
    const t = await p.textContent(".timer");
    check(/00:00:0[1-9]/.test(t), `Laufzeit läuft (${t})`);
    check((await p.textContent(".hero h2")).includes("Jour fixe <b>Test</b>"), "Titel als Text");
    check(await p.$(".rec-pill") !== null, "Aufnahme-Anzeige in der Titelleiste");
    await shot(p, "recording_1366x768_light");
    // 0.4.3: the remote side is not recorded -> prominent warning with one-click "Umschalten"
    await p.evaluate(() => window.__routeAlert());
    await p.waitForSelector("[data-testid=route-alert]");
    check((await p.textContent("[data-testid=route-alert]")).includes("Gegenseite wird nicht aufgenommen – Ton läuft über Kopfhörer"), "Warnung „Gegenseite wird nicht aufgenommen“");
    check((await p.textContent("[data-testid=route-line]")).includes("Gegenseite: Lautsprecher"), "aufgenommene Geräte sichtbar");
    await shot(p, "route_alert_1366x768_light");
    await p.click("[data-testid=route-alert] [data-act=route-switch]");
    await p.waitForSelector("[data-testid=route-alert]", { state: "detached" });
    check((await calls(p)).some(c => c[0] === "route_switch") && (await p.textContent("[data-testid=route-line]")).includes("(Teams gibt hier aus)"), "„Umschalten“ ruft route_switch, Warnung weg");
    await p.evaluate(() => window.__countdown(24));
    await p.waitForSelector(".countdown");
    check((await p.textContent(".countdown")).includes("Weiter aufnehmen"), "Countdown mit „Weiter aufnehmen“");
    await shot(p, "countdown_1366x768_light");
    await p.click(".countdown [data-act=stopnow]");
    await p.waitForSelector(".modal .pipe");
    const handoff = await p.$("input[data-plan=handoff]");
    check(handoff && await handoff.isChecked(), "Übergabe-Häkchen standardmäßig gesetzt (Entscheidung 4)");
    // the window may come up while the user types elsewhere: Enter/Space must not answer the question
    check(await p.evaluate(() => document.activeElement.tagName !== "BUTTON" && !!document.activeElement.closest(".modal")), "Fokus im Dialog, nicht auf einer Schaltfläche");
    await p.keyboard.press("Enter");
    await p.keyboard.press(" ");
    check(await p.$(".modal .pipe") !== null && !(await answers(p)).some(a => a && a.choice === "full"), "Enter/Leertaste verarbeiten nicht");
    await shot(p, "postcall_1366x768_light");
    await p.click(".modal-foot [data-c=full]");
    await p.waitForSelector(".work .bar", { timeout: 3000 });
    await shot(p, "pipeline_1366x768_light");
    const pc = (await answers(p)).find(x => x.result && x.result.choice === "full");
    check(pc && pc.result.plan.handoff === true && pc.result.plan.transcript === true, "Plan mit Übergabe gesendet");
    await p.waitForSelector(".snack", { timeout: 4000 });
    check((await p.evaluate(() => window.__jsErrors || [])).length === 0, "keine JS-Fehler gemeldet");
    check(p.__errors.length === 0, `Konsole: ${p.__errors.join("; ")}`);
  });

  await scenario("start_ask_dismiss_starts_nothing", async check => {
    const p = await page(browser, { mode: "ask" });
    await p.click("#topbar [data-act=start]");
    await p.waitForSelector(".modal[role=dialog]");
    await p.click(".modal-foot [data-act=dlg-cancel]");
    await p.waitForTimeout(200);
    const a = await answers(p);
    check(a.length === 1 && a[0].result.action === "cancel", "„Nicht aufnehmen“ = cancel");
    check(await p.$(".hero.recording") === null, "keine Aufnahme");
  });

  await scenario("start_confirm_needs_checkbox", async check => {
    const p = await page(browser, { mode: "confirm" });
    await p.click("#topbar [data-act=start]");
    await p.waitForSelector("#st-check");
    check(await p.isDisabled("#st-go"), "Start gesperrt ohne Häkchen");
    check(!(await p.isChecked("#st-check")), "Häkchen nie vorausgewählt");
    await shot(p, "consent_confirm_1366x768_light");
    await p.keyboard.press("Escape");
    await p.waitForTimeout(150);
    check((await answers(p))[0].result.action === "cancel", "Esc = abbrechen");
    await p.click("#topbar [data-act=start]");
    await p.waitForSelector("#st-check");
    await p.check("#st-check");
    check(!(await p.isDisabled("#st-go")), "Start nach Häkchen aktiv");
    await p.click("#st-go");
    await p.waitForSelector(".hero.recording");
    const a = (await answers(p)).pop();
    check(a.result.checked === true, "Häkchen wird übermittelt");
  });

  await scenario("start_ask_cloud_variant", async check => {
    const p = await page(browser, { mode: "ask", extra: "window.__CLOUD = true;" });
    await p.click("#topbar [data-act=start]");
    await p.waitForSelector("#st-statement");
    const fix = JSON.parse(FIX);
    check((await p.textContent("#st-statement")).trim() === fix.start_ask_cloud.statement, "Anthropic-Hinweistext exakt");
    check((await p.textContent(".dlg-statement")).includes("Anthropic"), "Cloud-Hinweis sichtbar");
  });

  await scenario("library_search_filters_hostile", async check => {
    const p = await page(browser, { route: "library" });
    await p.waitForSelector(".rec-item");
    const n = (await p.$$(".rec-item")).length;
    check(n === 5, `5 Aufnahmen (${n})`);
    await p.fill("#q", "Kessler");
    await p.waitForTimeout(450);
    check((await p.$$(".rec-item")).length === 1, "Suche filtert");
    await p.fill("#q", "");
    await p.waitForTimeout(450);
    await p.click("[data-act=filter][data-f=speakers_open]");
    await p.waitForTimeout(250);
    check((await p.$$(".rec-item")).length === 1, "Filter „Sprecher offen“");
    await p.click("[data-act=filter][data-f=all]");
    await p.waitForTimeout(250);
    await p.click(".rec-item[data-id='2026-11-13_1400_Jour-fixe']");
    await p.waitForSelector(".reader h2");
    check((await p.$$(".reader table tr")).length >= 3, "Tabelle gerendert");
    await shot(p, "library_1366x768_light");
    await p.click("[data-act=tab][data-tab=transcript]");
    await p.waitForSelector(".utt");
    const t0 = Date.now();
    const shown = (await p.$$(".utt")).length;
    check(shown > 250 && shown <= 300, `Transkript seitenweise (${shown})`);
    await p.evaluate(() => { const d = document.querySelector(".lib-detail"); d.scrollTop = d.scrollHeight; });
    await p.waitForTimeout(400);
    const more = (await p.$$(".utt")).length;
    check(more > 300, `Nachladen beim Scrollen (${more})`);
    check(Date.now() - t0 < 4000, "2-Std-Transkript ohne Hänger");
    await shot(p, "transcript_1366x768_light");
    // hostile strings: shown as text, nothing executed
    await p.click(".rec-item[data-id='2026-11-18_1000_Hostile']");
    await p.waitForSelector("[data-act=tab][data-tab=summary]");
    await p.click("[data-act=tab][data-tab=summary]");
    await p.waitForSelector(".reader p");
    await p.evaluate(() => { const d = document.querySelector(".lib-detail"); d.scrollTop = 0; });
    const xss = await p.evaluate(() => window.__xss);
    check(xss === undefined, `kein Skript ausgeführt (${xss})`);
    const injected = await p.evaluate(() => document.querySelectorAll("#main img, #main script, #main [onerror], #main [onload], #main [onmouseover], #main a[href^='javascript']").length);
    check(injected === 0, `keine eingeschleusten Elemente (${injected})`);
    check((await p.textContent("#det-title")).includes('<img src=x onerror="window.__xss=1">'), "Titel wörtlich als Text");
    check((await p.textContent(".reader")).includes("<script>window.__xss=2</script>"), "Markdown-HTML wörtlich");
    await shot(p, "hostile_1366x768_light");
  });

  await scenario("speaker_review_assign", async check => {
    const p = await page(browser, { route: "library" });
    await p.waitForSelector(".rec-item");
    await p.click(".rec-item[data-id='2026-11-20_1100_Kundengespraech']");
    await p.waitForSelector(".det-actions [data-key=review]");
    await p.click(".det-actions [data-key=review]");
    await p.waitForSelector(".modal.review");
    await shot(p, "speakers_1366x768_light");
    const radios = await p.$$(".modal.review input[type=radio]");
    check(radios.length >= 4, `Auswahl je Stimme (${radios.length})`);
    const firstName = await p.evaluate(() => document.querySelector(".modal.review input[type=radio]").value);
    await p.click(".modal.review .choice >> nth=0");
    await p.waitForTimeout(100);
    check(await p.isChecked(".modal.review input[type=radio] >> nth=0"), "Auswahl übernommen");
    await p.fill("[data-other] >> nth=1", "Karl Kunde");
    await p.click(".modal.review [data-a=sample]").catch(() => {});
    await p.click(".modal-foot [data-a=apply]");
    await p.waitForTimeout(200);
    const a = (await answers(p)).pop();
    check(a && a.result.action === "apply", "Übernehmen");
    const asg = a.result.assignments;
    check(asg[0].name === firstName && asg[1].name === "Karl Kunde", `Zuordnungen ${JSON.stringify(asg)}`);
    const fix = JSON.parse(FIX);
    check(fix.review.rows.some(r => r.choices.some(c => c.kind === "self" && c.label.startsWith("Das bin ich"))), "„Das bin ich“ angeboten");
    check(await p.evaluate(() => window.__xss) === undefined, "Hörprobe/Text sicher");
  });

  await scenario("speaker_review_suggestions_and_why", async check => {
    const p = await page(browser, { route: "library" });
    await p.waitForSelector(".rec-item");
    await p.evaluate(() => window.__dialog("review", window.__FIX.review_suggest));
    await p.waitForSelector(".modal.review");
    const why = await p.$$(".modal.review details summary");
    check(why.length >= 2, `„Warum?“ je Stimme (${why.length})`);
    check((await p.textContent(".modal.review")).includes("Vorschlag · Ähnlichkeit 0.61"), "Vorschlag mit Ähnlichkeit");
    await p.click(".modal-foot [data-a=suggest]");
    await p.waitForTimeout(200);
    const a = (await answers(p)).pop();
    const fix = JSON.parse(FIX);
    check(a && a.result.action === "apply" && a.result.assignments[0].name === fix.review_suggest.rows[0].preselect,
      `Alle Vorschläge übernehmen ${JSON.stringify(a && a.result)}`);
  });

  await scenario("settings_roundtrip", async check => {
    const p = await page(browser, { route: "settings" });
    await p.waitForSelector(".subnav");
    check((await p.textContent(".set-col")).includes("Neue Oberfläche (Vorschau)"), "Schalter für die neue Oberfläche");
    check((await p.textContent(".set-col")).includes("Windows-App-Modus"), "Hinweis: Darstellung folgt Windows");
    await p.check("input[data-field='ui.frontend'][value=web]");
    await p.selectOption("select[data-field='ui.theme']", "dark");
    check(await p.evaluate(() => document.documentElement.dataset.theme) === "dark", "Dunkel sofort sichtbar");
    await p.fill("input[data-field='hotkey.toggle']", "kaputt");
    await p.click("[data-act=save-settings]");
    await p.waitForSelector("#notices .banner-err");
    check((await p.textContent("#notices")).includes("kaputt"), "Fehler bei ungültigem Tastenkürzel");
    await p.fill("input[data-field='hotkey.toggle']", "ctrl+alt+shift+r");
    await p.click("[data-act=setpage][data-page=summary]");
    await p.check("input[data-field='summary.provider'][value=anthropic]");
    await p.click("[data-act=save-settings]");
    await p.waitForSelector(".modal [data-act=ask-ok]");
    await shot(p, "settings_confirm_1366x768_dark");
    await p.click(".modal [data-act=ask-ok]");
    await p.waitForTimeout(300);
    const saved = await p.evaluate(() => window.__saved);
    check(saved && saved.confirmed.includes("cloud") && saved.patch["ui.frontend"] === "web" && saved.patch["ui.theme"] === "dark", `gespeichert ${JSON.stringify(saved)}`);
    await p.click("[data-act=setpage][data-page=recording]");
    check((await p.textContent(".set-col")).includes("Eine Frage vor der Aufnahme"), "Einwilligungsmodus einstellbar");
    check((await p.textContent(".set-col")).includes("Verantwortung"), "Hinweis auf die Verantwortung");
    await shot(p, "settings_recording_1366x768_dark");
  });

  await scenario("speed_profiles_benchmark", async check => {
    const p = await page(browser, { route: "settings" });
    await p.waitForSelector(".subnav");
    await p.click("[data-act=setpage][data-page=transcription]");
    await p.waitForSelector("input[data-field='transcription.profile'][value=ausgewogen]");
    check(await p.isChecked("input[data-field='transcription.profile'][value=ausgewogen]"), "Ausgewogen ist Standard");
    const txt = await p.textContent(".set-col");
    check(txt.includes("Geschwindigkeit") && txt.includes("Akkubetrieb") && txt.includes("2 parallelen Spuren"), "Tempo-Karte mit Hinweis");
    check(txt.includes("auf Notebooks anhalten") && txt.includes("Sparmodus"), "Verhalten während eines Anrufs wählbar");
    await p.check("input[data-field='transcription.profile'][value=genau]");
    await p.click("[data-act=bench]");
    await p.waitForSelector(".modal [data-act=ask-ok]");
    await p.click(".modal [data-act=ask-ok]");
    await p.waitForTimeout(200);
    check((await calls(p)).some(c => c[0] === "benchmark" && c[1] === "start"), "Messung gestartet");
    await p.evaluate(() => window.cr.emit("bench", { status: "misst ausgewogen – 2 parallele Spuren", fraction: 0.4 }));
    await p.waitForTimeout(100);
    check((await p.textContent(".set-col")).includes("misst ausgewogen"), "Fortschritt der Messung");
    await p.evaluate(() => window.cr.emit("bench", { status: "Messung abgeschlossen.", fraction: 1, done: true, speed: { plan: "x", lines: ["Gewählt: 2 Spur(en) × 4 Threads"], power: "", running: false } }));
    await p.waitForTimeout(150);
    check((await p.textContent(".set-col")).includes("Gewählt: 2 Spur(en) × 4 Threads"), "Ergebnis angezeigt");
    await p.click("[data-act=save-settings]");
    await p.waitForTimeout(200);
    const saved = await p.evaluate(() => window.__saved);
    check(saved && saved.patch["transcription.profile"] === "genau", `Profil gespeichert ${JSON.stringify(saved && saved.patch)}`);
    await shot(p, "settings_speed_1366x768");
    // re-transcription: the profile for this one run
    await p.evaluate(() => window.cr.emit("dialog", { id: "rt1", kind: "retranscribe", data: JSON.parse(JSON.stringify(window.__FIX.retranscribe)) }));
    await p.waitForSelector(".modal input[data-prof=schnell]");
    await p.check(".modal input[data-prof=schnell]");
    await p.click(".modal [data-act=rt-ok]");
    await p.waitForTimeout(150);
    const a = (await answers(p)).pop();
    check(a && a.result.profile === "schnell" && a.result.language === "auto", `Antwort ${JSON.stringify(a)}`);
  });

  await scenario("errors_and_notices", async check => {
    const p = await page(browser);
    await p.evaluate(() => window.cr.emit("notify", { title: "Verarbeitung fehlgeschlagen", message: "<b>x</b> keine Verbindung", level: "error", hint: { next: "VPN pausieren", action: "open_log", label: "Protokoll öffnen" } }));
    await p.waitForSelector("#notices .banner-err");
    check((await p.textContent("#notices")).includes("<b>x</b>"), "Fehlertext als Text");
    check(await p.$("#notices [data-act=hint]") !== null, "Knopf für den nächsten Schritt");
    await p.click("#notices [data-act=hint]");
    check((await calls(p)).some(c => c[0] === "open_path" && c[1] === "log"), "Protokoll öffnen");
    await p.evaluate(() => window.cr.emit("dialog", { id: "zz", kind: "info", data: { title: "Keine Übergabe möglich", message: "Für diese Aufnahme gibt es noch keine Zusammenfassung." } }));
    await p.waitForSelector(".modal");
    await p.keyboard.press("Escape");
    await p.waitForTimeout(150);
    check(await p.$(".modal") === null, "Info-Dialog per Esc");
    // the page recovers after a reload with an open Python dialog
    const p2 = await page(browser, { extra: "window.__REOPEN = true;" });
    await p2.evaluate(() => window.cr.emit("dialog", { id: "re1", kind: "after_recording", data: JSON.parse(JSON.stringify(window.__FIX.after_recording)) }));
    await p2.waitForSelector(".modal .pipe");
    check(true, "");
  });

  await scenario("keyboard", async check => {
    const p = await page(browser, { route: "library" });
    await p.waitForSelector(".rec-item");
    await p.keyboard.press("Control+f");
    check(await p.evaluate(() => document.activeElement.id) === "q", "Strg+F fokussiert die Suche");
    await p.keyboard.press("ArrowDown");
    await p.waitForTimeout(200);
    check(await p.evaluate(() => document.activeElement.classList.contains("rec-item")), "Pfeil nach unten in die Liste");
    await p.keyboard.press("ArrowDown");
    await p.waitForTimeout(300);
    const sel = await p.$$eval(".rec-item[aria-selected=true]", e => e.length);
    check(sel === 1, "Auswahl mit Pfeiltasten");
    await p.click("[data-act=menu][data-menu=more]");
    await p.waitForSelector(".menu");
    await p.keyboard.press("ArrowDown");
    check(await p.evaluate(() => document.activeElement.getAttribute("role")) === "menuitem", "Menü per Pfeiltaste");
    await p.keyboard.press("Escape");
    check(await p.$(".menu") === null, "Esc schließt Menü");
    await p.click("#topbar [data-act=start]");
    await p.waitForSelector(".modal");
    for (let i = 0; i < 12; i++) await p.keyboard.press("Tab");
    check(await p.evaluate(() => !!document.activeElement.closest(".modal")), "Fokusfalle im Dialog");
    const focusVisible = await p.evaluate(() => getComputedStyle(document.activeElement).outlineStyle !== "none" || getComputedStyle(document.activeElement).boxShadow !== "none");
    check(focusVisible, "Fokus sichtbar");
  });

  // event pickers with 25 events of a day and titles up to 120 characters (user report: entries clipped
  // and unreadable in the "Anderer Termin" pull-down): every entry listed, reachable, inside the window
  async function clippedOptions(p, listSel, itemSel) {
    return p.evaluate(([ls, is]) => {
      const out = [];
      const list = document.querySelector(ls); if (!list) return ["Liste fehlt"];
      const lr = list.getBoundingClientRect();
      if (lr.left < -1 || lr.right > innerWidth + 1 || lr.top < -1 || lr.bottom > innerHeight + 1) out.push(`Liste außerhalb des Fensters ${Math.round(lr.left)},${Math.round(lr.top)}–${Math.round(lr.right)},${Math.round(lr.bottom)}`);
      for (const o of list.querySelectorAll(is)) {
        if (o.hidden) continue;
        o.scrollIntoView({ block: "nearest" });
        const r = o.getBoundingClientRect(), l = list.getBoundingClientRect();
        if (r.left < l.left - 1 || r.right > l.right + 1) out.push(`waagrecht abgeschnitten: ${o.textContent.trim().slice(0, 40)}`);
        if (r.top < l.top - 1 || r.bottom > l.bottom + 1) out.push(`nicht erreichbar: ${o.textContent.trim().slice(0, 40)}`);
        for (const el of o.querySelectorAll("*")) {
          if (el.closest(".evo-l1")) continue;  // line one: ellipsis by design, full text on hover/focus (checked below)
          if (el.scrollWidth > el.clientWidth + 2 && getComputedStyle(el).overflowX !== "visible") out.push(`Text abgeschnitten: ${el.textContent.trim().slice(0, 40)}`);
        }
      }
      return out.slice(0, 6);
    }, [listSel, itemSel]);
  }
  const fullOnFocus = (p, sel) => p.evaluate(s => {
    const l1 = document.activeElement && document.activeElement.querySelector(s);
    if (!l1) return "kein fokussierter Eintrag";
    return l1.scrollWidth <= l1.clientWidth + 1 ? "" : `${l1.scrollWidth}>${l1.clientWidth}`;
  }, sel);
  for (const [w, hgt, zoom] of [[1366, 768, 1.5], [1920, 1080, 1.25], [1366, 768, 1]]) {
    await scenario(`event_picker_25_${w}_z${Math.round(zoom * 100)}`, async check => {
      const p = await page(browser, { w, h: hgt, zoom, extra: "window.__FIX.calendar = window.__FIX.calendar_many;" });
      await p.click("#ev-btn");
      await p.waitForSelector("#ev-pop");
      check(await p.evaluate(() => document.activeElement.id) === "ev-q", "Filterfeld hat den Fokus");
      check(await p.$$eval("#ev-list .evo", els => els.length) === 25, "alle 25 Termine gelistet");
      const c = await clippedOptions(p, "#ev-list", ".evo");
      check(c.length === 0, `Popover: ${c.join(" | ")}`);
      const o = await overflow(p);
      check(o.length === 0, `Überlauf: ${o.join(" | ")}`);
      await p.evaluate(() => { document.querySelector("#ev-list").scrollTop = 0; });
      await shot(p, `event-picker_${w}_z${Math.round(zoom * 100)}`);
      await p.keyboard.press("ArrowDown");
      check(await p.evaluate(() => document.activeElement.classList.contains("evo")), "Pfeil nach unten: erster Termin");
      check(await fullOnFocus(p, ".evo-l1") === "", "fokussierter Eintrag zeigt den ganzen Titel");
      await p.keyboard.press("End");
      check(await p.evaluate(() => document.activeElement === [...document.querySelectorAll("#ev-list .evo")].pop()), "Ende: letzter Termin");
      check(await fullOnFocus(p, ".evo-l1") === "", "letzter Eintrag ganz lesbar");
      await shot(p, `event-picker-end_${w}_z${Math.round(zoom * 100)}`);
      await p.keyboard.press("Home");
      await p.keyboard.type("daten");  // type-to-filter from the list
      const vis = await p.$$eval("#ev-list .evo", els => els.filter(e => !e.hidden).length);
      check(vis > 0 && vis < 25, `Filter „daten“: ${vis} Treffer`);
      await p.keyboard.press("ArrowDown");
      const subject = await p.evaluate(() => document.activeElement.querySelector(".evo-s").textContent);
      await p.keyboard.press("Enter");
      await p.waitForTimeout(150);
      check(await p.$("#ev-pop") === null, "Enter wählt und schließt");
      check((await p.textContent("#h-now")).trim() === subject.trim(), "gewählter Termin im Bereich „Aufnehmen“");
      await p.click("#ev-btn");
      await p.keyboard.press("Escape");
      check(await p.$("#ev-pop") === null && await p.evaluate(() => document.activeElement.id) === "ev-btn", "Esc schließt, Fokus zurück");
      await p.evaluate(() => window.__dialog("event", window.__FIX.event_many));
      await p.waitForSelector("#evd-list");
      check(await p.$$eval("#evd-list .evc", els => els.length) === 25, "Termin zuordnen: alle 25 Termine");
      const c2 = await clippedOptions(p, "#overlay .modal-body", ".evc");
      check(c2.length === 0, `Termin zuordnen: ${c2.join(" | ")}`);
      const o2 = await overflow(p);
      check(o2.length === 0, `Termin zuordnen, Überlauf: ${o2.join(" | ")}`);
      await p.evaluate(() => { document.querySelector("#overlay .modal-body").scrollTop = 0; });
      const checkedFull = await p.evaluate(() => { const l = document.querySelector(".evc:has(input:checked) .evo-l1"); return l && l.scrollWidth <= l.clientWidth + 1; });
      check(checkedFull, "gewählter Termin im Dialog ganz lesbar");
      await p.fill("#evd-q", "krämer");
      const vis2 = await p.$$eval("#evd-list .evc", els => els.filter(e => !e.hidden).length);
      check(vis2 === 5, `Dialog-Filter „krämer“: ${vis2} Treffer`);
      await shot(p, `event-assign_${w}_z${Math.round(zoom * 100)}`);
      check(p.__errors.length === 0, `Konsole: ${p.__errors.join("; ")}`);
      await p.context().close();
    });
  }

  // recording indicator (own window): no 1-s polling while it is hidden (pre-created or after the recording)
  await scenario("indicator_polls_only_while_shown", async check => {
    const ctx = await browser.newContext({ viewport: { width: 380, height: 64 } });
    const p = await ctx.newPage();
    p.__errors = [];
    p.on("pageerror", e => p.__errors.push(e.message));
    await p.addInitScript({ content: `window.__polls = 0; const st = { recording: { on: true, title: "Jour fixe", elapsed: 5 }, autostop: {} };
      window.pywebview = { __fake: true, api: { ready: () => Promise.resolve({ state: st, toast: {}, theme: "light", visible: false }),
        state: () => { window.__polls += 1; return Promise.resolve(st); }, log_js_error: () => Promise.resolve(true) } };
      setTimeout(() => window.dispatchEvent(new Event("pywebviewready")), 0);` });
    await p.goto(BASE.replace("index.html", "indicator.html"));
    await p.waitForTimeout(2300);
    check(await p.evaluate(() => window.__polls) === 0, "versteckt: keine Abfrage");
    await p.evaluate(() => window.cr.emit("visible", { on: true }));
    // 0.4.4: Python pushes the state once a second - the page polls only as a fallback (every 5 s, and only
    // when no push came for 4 s)
    await p.evaluate(() => { window.__pushT = setInterval(() => window.cr.emit("state", { recording: { on: true, title: "Jour fixe", elapsed: 6 }, autostop: {} }), 1000); });
    await p.waitForTimeout(5600);
    check(await p.evaluate(() => window.__polls) === 0, "sichtbar mit Ereignissen: keine eigene Abfrage");
    await p.evaluate(() => clearInterval(window.__pushT));
    await p.waitForTimeout(10600);
    const n = await p.evaluate(() => window.__polls);
    check(n >= 1 && n <= 3, `sichtbar ohne Ereignisse: Ersatzabfrage alle 5 s (${n})`);
    await p.evaluate(() => window.cr.emit("visible", { on: false }));
    await p.waitForTimeout(200);
    const m = await p.evaluate(() => window.__polls);
    await p.waitForTimeout(2300);
    check(await p.evaluate(() => window.__polls) === m && !(await p.evaluate(() => window.cr.polling())), "wieder versteckt: Abfrage gestoppt");
    check(p.__errors.length === 0, `Konsole: ${p.__errors.join("; ")}`);
    await ctx.close();
  });

  await scenario("processing_paused_during_call", async check => {
    const p = await page(browser);
    await p.evaluate(() => { const st = window.__state(); st.queue = { current: { id: 3, rec: "2026-11-13_1400_Jour-fixe", title: "Jour fixe", step: "transcribe", step_label: "Transkription", fraction: -1, message: "Verarbeitung pausiert, solange ein Call läuft (Aufnahme läuft)", line: "", steps: ["finalize", "transcribe", "render"], cancel_requested: false }, pending: [] };
      st.throttle = { action: "pause", override: false, reason: "Aufnahme läuft", mode: "auto", resolved: "pause", text: "Verarbeitung pausiert, solange ein Call läuft" };
      window.cr.emit("state", JSON.parse(JSON.stringify(st))); });
    await p.waitForSelector("[data-testid=paused]");
    check((await p.textContent("[data-testid=paused]")).includes("Verarbeitung pausiert, solange ein Call läuft"), "Hinweis: pausiert");
    check(await p.$(".bar.paused") !== null && await p.$(".bar.indet") === null, "stiller Balken statt Animation");
    await p.click("[data-act=process-anyway]");
    await p.waitForSelector("[data-testid=override]");
    check((await calls(p)).some(c => c[0] === "process_anyway"), "Trotzdem jetzt verarbeiten ruft Python");
    check(p.__errors.length === 0, `Konsole: ${p.__errors.join("; ")}`);
    await p.context().close();
  });

  await scenario("nano_experiment_and_backlog", async check => {
    const p = await page(browser, { route: "settings" });
    await p.waitForSelector(".subnav");
    await p.click("[data-act=setpage][data-page=transcription]");
    await p.waitForSelector("[data-testid=nano]");
    let txt = await p.textContent("[data-testid=nano]");
    check(txt.includes("nicht eingerichtet") && txt.includes("Whisper bleibt der Standard"), "Karte: nicht eingerichtet");
    check(await p.$("select[data-field='transcription.engine']") !== null, "Erkennung wählbar");
    check((await p.textContent(".set-col")).includes("Rückstand begrenzen"), "Rückstandsgrenze einstellbar");
    await p.click("[data-act=nano][data-a=install]");
    await p.waitForSelector(".modal [data-act=ask-ok]");
    const plan = await p.textContent(".modal");
    check(plan.includes("torch 2.15.0") && plan.includes("huggingface.co") && plan.includes("Selbsttest"), "Plan mit Paketen, Quellen und Selbsttest");
    await p.click(".modal [data-act=ask-ok]");
    await p.waitForFunction(() => document.querySelector("[data-testid=nano-compare]"));
    check((await calls(p)).some(c => c[0] === "nano_experiment" && c[1] === "install"), "Einrichtung gestartet");
    txt = await p.textContent("[data-testid=nano]");
    check(txt.includes("eingerichtet") && txt.includes("6,2-mal schneller"), "eingerichtet, Vergleich sichtbar");
    check(await p.$("[data-act=nano][data-a=compare]") !== null && await p.$("[data-act=nano][data-a=remove]") !== null, "Vergleichen und Entfernen");
    await p.click("[data-testid=nano-compare] details summary");
    check((await p.textContent("table.diff")).includes("Kremer"), "Unterschiede nebeneinander");
    check(await p.evaluate(() => !window.__xss), "kein Skript aus dem Text");
    const o = await overflow(p);
    check(o.length === 0, `Überlauf: ${o.join(" | ")}`);
    await shot(p, "settings_nano_1366x768");
    // the backlog notice on the home view
    await p.click("[data-act=go][data-to=home]").catch(() => {});
    await p.evaluate((bl) => { const st = window.__state(); st.queue = { current: { id: 3, rec: "2026-11-13_1400_Jour-fixe", title: "Jour fixe", step: "transcribe", step_label: "Transkription", fraction: 0.2, message: "", line: "", steps: ["finalize", "transcribe", "render"], cancel_requested: false }, pending: [{ id: 4, rec: "b", title: "B" }, { id: 5, rec: "c", title: "C" }] };
      st.throttle = { action: "gentle", override: false, reason: "Teams-Anruf läuft", mode: "auto", resolved: "pause", backlog: "3 Aufnahmen warten, die älteste seit 14 h (Grenze 12 h)", text: "Verarbeitung läuft gedrosselt weiter, obwohl ein Call läuft: 3 Aufnahmen warten" };
      st.backlog = bl; window.cr.emit("state", JSON.parse(JSON.stringify(st))); }, JSON.parse(JSON.stringify(await p.evaluate(() => window.__FIX.state_backlog))));
    await p.waitForSelector("[data-testid=backlog]");
    check((await p.textContent("[data-testid=backlog]")).includes("3 Aufnahmen warten, die älteste seit 14 h"), "Rückstand angezeigt");
    await p.click("[data-act=process-backlog]");
    await p.waitForTimeout(150);
    check((await calls(p)).some(c => c[0] === "process_backlog"), "Jetzt verarbeiten ruft Python");
    check(p.__errors.length === 0, `Konsole: ${p.__errors.join("; ")}`);
    await p.context().close();
  });

  await scenario("audio_diagnostics_card", async check => {
    const p = await page(browser, { route: "setup", zoom: 1.5 });
    await p.click("[data-act=diag][data-live='0']");
    await p.waitForSelector(".diag-out");
    check((await p.textContent(".diag-out")).includes("kein PortAudio"), "Stand angezeigt");
    await p.click("[data-act=diag][data-live='1']");
    await p.waitForFunction(() => document.querySelector(".diag-out") && document.querySelector(".diag-out").textContent.includes("<< CallRecorder"));
    const o = await overflow(p);
    check(o.length === 0, `Überlauf: ${o.join(" | ")}`);
    check((await calls(p)).some(c => c[0] === "audio_diagnostics" && c[1] === true), "Live-Liste nur auf Klick");
    await p.click("[data-act=perf]");
    await p.waitForFunction(() => { const v = document.querySelector("[data-testid=perf-verdict]"); return v && v.textContent.includes("ms-teams.exe"); });
    check((await calls(p)).some(c => c[0] === "perf_report"), "Last messen ruft Python");
    const o2 = await overflow(p);
    check(o2.length === 0, `Überlauf nach Lastmessung: ${o2.join(" | ")}`);
    await shot(p, "setup-diagnostics_z150");
    check(p.__errors.length === 0, `Konsole: ${p.__errors.join("; ")}`);
    await p.context().close();
  });

  // layout matrix: no horizontal overflow, light/dark, 100/125/150 %
  const sizes = [[1366, 768], [1920, 1080]], zooms = [1, 1.25, 1.5];
  for (const [w, hgt] of sizes) for (const zoom of zooms) for (const theme of ["light", "dark"]) {
    if (w === 1920 && zoom !== 1) continue;
    await scenario(`layout_${w}x${hgt}_z${Math.round(zoom * 100)}_${theme}`, async check => {
      for (const route of ["home", "library", "setup", "settings"]) {
        const p = await page(browser, { w, h: hgt, zoom, theme, route, extra: route === "home" && theme === "dark" ? "window.__NOCAL = true;" : "" });
        await p.waitForTimeout(route === "library" ? 500 : 250);
        const o = await overflow(p);
        check(o.length === 0, `${route}: ${o.join(" | ")}`);
        const tag = `${w}x${hgt}${zoom !== 1 ? `_z${Math.round(zoom * 100)}` : ""}_${theme}`;
        if ((w === 1920 && route !== "setup") || (zoom === 1.5 && route !== "settings") || (zoom === 1.25 && route === "home") || (theme === "dark" && w === 1366 && zoom === 1)) await shot(p, `${route}_${tag}`);
        if (route === "home") {
          for (const kind of ["start", "after_recording", "review", "handoff"]) {
            const data = kind === "start" ? "start_ask" : kind;
            await p.evaluate(([k, d]) => window.cr.emit("dialog", { id: `x-${k}`, kind: k, data: JSON.parse(JSON.stringify(window.__FIX[d])) }), [kind, data]);
            await p.waitForSelector(".modal");
            await p.waitForTimeout(120);
            const o2 = await overflow(p);
            check(o2.length === 0, `Dialog ${kind}: ${o2.join(" | ")}`);
            if (zoom === 1.5 || (w === 1920 && kind === "review")) await shot(p, `dlg-${kind}_${tag}`);
            await p.evaluate(k => window.cr.emit("dialog_close", { id: `x-${k}` }), kind);
          }
        }
        check(p.__errors.length === 0, `${route} Konsole: ${p.__errors.join("; ")}`);
        await p.context().close();
      }
    });
  }

  // 0.5.1: the list of another day is never shown; failures are visible; hidden window; the button; keys
  await scenario("calendar_new_day_failures_and_button", async check => {
    const fix = JSON.parse(FIX);
    const oldSubject = fix.calendar_old_day.events[0].subject, todaySubject = fix.calendar_today.events[0].subject;
    const p = await page(browser, { extra: "window.__CAL = 'calendar_old_day';" });
    await p.waitForTimeout(400);
    const txt = await p.textContent("#main");
    check(!txt.includes(oldSubject), `Termin eines anderen Tages nie angezeigt (${oldSubject})`);
    check((await calls(p)).filter(c => c[0] === "get_calendar").length <= 3, "kein Endlos-Nachladen bei falschem Tag");
    // Python pushes after each refresh: today's list (stale, sign-in broken)
    await p.evaluate(() => window.cr.emit("calendar", window.__FIX.calendar_signin));
    await p.waitForSelector("[data-testid=cal-problem]");
    const prob = await p.textContent(".hero [data-testid=cal-problem]");
    check(prob.includes("abgelaufen"), `Grund sichtbar (${prob})`);
    check(await p.$(".hero [data-testid=cal-problem] [data-key=login]") !== null, "„Erneut bei Microsoft anmelden“ im Startbereich");
    // review 0.5.1: a list of TODAY that could not be refreshed still pre-selects the meeting starting now (with the problem shown)
    check(await p.$(`.hero [data-act=start][data-choice="${fix.calendar_signin.events[0].key}"]`) !== null, "veraltet, aber von heute: laufender Termin vorausgewählt");
    await shot(p, "calendar_signin_1366x768_light");
    await p.click(".hero [data-testid=cal-problem] [data-key=login]");
    await p.waitForTimeout(100);
    check((await calls(p)).some(c => c[0] === "setup_action" && c[1] === "login"), "Anmelden ruft setup_action login");
    // an explicit pick from today's (stale) list is sent by key, not by index
    await p.click("#ev-btn");
    await p.click("#ev-list .evo");
    await p.click(".hero [data-act=start]");
    await p.waitForTimeout(100);
    const st = (await calls(p)).filter(c => c[0] === "start_recording").pop();
    check(st && st[1] === fix.calendar_signin.events[0].key, `Start mit Schlüssel (${st && st[1]})`);
    await p.evaluate(() => window.cr.emit("dialog_close", { id: window.__lastDialog.id }));
    // the button reports failure, then success
    await p.evaluate(() => { window.__CALFORCE = "calendar_refreshed_fail"; });
    await p.click("[data-act=refresh-cal]");
    await p.waitForSelector(".snack.err");
    check((await p.textContent(".snack")).includes("Termine nicht aktualisiert"), "Knopf meldet Fehlschlag");
    await p.evaluate(() => { window.__CALFORCE = "calendar_refreshed_ok"; });
    await p.click("[data-act=refresh-cal]");
    await p.waitForFunction(() => document.querySelector(".snack") && document.querySelector(".snack").textContent.includes("Termine aktualisiert –"));
    check(await p.$("[data-testid=cal-problem]") === null, "nach Erfolg kein Hinweis mehr");
    check((await p.textContent("#main")).includes(todaySubject), "Termin von heute sichtbar");
    // review 0.5.1: a meeting that starts later (here in 30 min) is never pre-selected for a call now
    const heroChoices = await p.$$eval(".hero [data-act=start]", els => els.map(e => e.dataset.choice));
    check(heroChoices.length > 0 && heroChoices.every(c => c === "manual"), `kommender Termin nicht vorausgewählt (${heroChoices})`);
    check((await p.textContent(".hero")).includes("Als Nächstes: " + todaySubject), "kommender Termin als Hinweis genannt");
    // hidden window (days in the tray): a push while hidden is drawn when shown, and shown = reload
    await p.evaluate(() => {
      Object.defineProperty(document, "hidden", { configurable: true, get: () => true });
      document.dispatchEvent(new Event("visibilitychange"));
      window.cr.emit("calendar", window.__FIX.calendar_outage);
    });
    await p.waitForTimeout(150);
    const before = (await calls(p)).filter(c => c[0] === "get_calendar").length;
    await p.evaluate(() => {
      window.__CAL = "calendar_outage";
      Object.defineProperty(document, "hidden", { configurable: true, get: () => false });
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await p.waitForSelector(".hero [data-testid=cal-problem]");
    check((await calls(p)).filter(c => c[0] === "get_calendar").length > before, "beim Zeigen neu geladen");
    const out = await p.textContent(".hero [data-testid=cal-problem]");
    check(out.includes("Stand:") && out.includes("nicht erreichbar"), `Ausfall mit Stand sichtbar (${out})`);
    await shot(p, "calendar_outage_1366x768_light");
    // stale start dialog says so
    await p.evaluate(() => { window.__STARTFIX = "start_stale"; });
    await p.click(".hero [data-act=start]");
    await p.waitForSelector("#st-calendar-warning");
    check((await p.textContent("#st-calendar-warning")).includes("Termin zuordnen"), "Startdialog: veraltet, ohne Termin");
    check((await p.inputValue("#st-title")) === "", "Startdialog: kein Titel aus altem Termin");
    await p.keyboard.press("Escape");
    // diagnostics card
    await p.evaluate(() => window.cr.emit("navigate", { route: "setup" }));
    await p.waitForSelector("[data-act=cal-diag]");
    await p.click("[data-act=cal-diag]");
    await p.waitForSelector("[data-testid=cal-diag]");
    check((await p.textContent("[data-testid=cal-diag]")).includes("ERNEUTE ANMELDUNG"), "Kalender-Diagnose sichtbar");
    check(p.__errors.length === 0, `Konsole: ${p.__errors.join("; ")}`);
  });

  await browser.close();
  console.log(JSON.stringify({ results }));
})();
