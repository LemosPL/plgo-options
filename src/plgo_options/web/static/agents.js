// Agents page: the B2 desk timetable as a task list, the strategy actually in
// force, the proposals with a route into Pricing, and the decision log.
// Self-contained; loads when the Agents nav item is clicked.
(function () {
  // Part B2's hour-by-hour table. Kept next to each agent so the screen reads
  // like the manual rather than like a job queue.
  const SCHEDULE = {
    "row-watcher":    { when: "every 5 min",   note: "spot vs Monday's rows" },
    "morning-open":   { when: "09:00",         note: "open: spot, MTM, rows, margin" },
    "optimizer":      { when: "09:30 · 16:00", note: "v4 sweep, two-curve check (B2a)" },
    "handover":       { when: "15:30",         note: "the six handover lines (B2b)" },
    "night-desk":     { when: "23:00",         note: "mark, cost, night orders" },
    "close-check":    { when: "02:00",         note: "orders live, margin ok" },
    "monday-pack":    { when: "Mon 07:30",     note: "the week, and the three decisions" },
    "monthly-review": { when: "1st, 08:00",    note: "dealing cost vs decay (A3)" },
  };
  const ORDER = ["morning-open", "optimizer", "row-watcher", "handover",
                 "night-desk", "close-check", "monday-pack", "monthly-review"];

  // Colour says what the agent DID, not merely that it ran.
  const C = { err: "#ef4444", prop: "#3b82f6", sent: "#8b5cf6",
              ok: "#10b981", idle: "#64748b" };

  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"]/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const asset = () => (typeof currentAsset !== "undefined" ? currentAsset : "ETH");
  let selected = null, PROPS = [], DOC = null, POLICY = {};
  // Proposals, gate log and decisions follow the ETH / FIL selector like every
  // other page; the strategy table and timetable still show both assets.
  const mine = () => PROPS.filter((p) => String(p.asset || "").toUpperCase() === asset());

  async function api(url, opts) {
    const r = await fetch(url, opts);
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.detail || r.statusText);
    return j;
  }

  const money = (v) => (v == null || v === "" || !isFinite(v)) ? "—"
    : (Math.abs(v) >= 1e6 ? "$" + (v / 1e6).toFixed(2).replace(/\.00$/, "") + "M"
    : Math.abs(v) >= 1e3 ? "$" + Math.round(v / 1e3) + "k" : "$" + Number(v).toFixed(0));
  const px = (a, v) => v == null ? "—"
    : (a === "FIL" ? Number(v).toFixed(4) : Number(v).toLocaleString());
  const day = (s) => s ? String(s).slice(0, 10) : "—";

  function state(run, nProps) {
    if (!run) return { c: C.idle, label: "never run" };
    if (run.status === "error") return { c: C.err, label: "error" };
    if (nProps) return { c: C.prop, label: nProps + " proposal" + (nProps > 1 ? "s" : "") };
    if (run.delivered) return { c: C.sent, label: "sent to Slack" };
    return { c: C.ok, label: "ran clean" };
  }

  // The optimizer row also shows the latest FIL KeyRock roll sweep (legs
  // within 20 days): it runs as its own agent, so the row alone looks stale.
  function keyrockRollLine() {
    const props = PROPS.filter((p) => p.agent === "roll_sweep" && String(p.asset).toUpperCase() === "FIL" &&
      (p.proposal || {}).roll && Number(p.proposal.roll.dte) <= 20 &&
      (p.proposal.legs || []).some((l) => l.kind !== "perp") &&
      (p.proposal.legs || []).every((l) => l.kind === "perp" || String(l.counterparty || "").toLowerCase() === "keyrock"));
    if (!props.length) return "";
    const last = props.reduce((m, p) => (p.created_at > m ? p.created_at : m), "");
    const n = props.filter((p) => p.status === "open").length;
    return '<div class="ag-task-s" style="color:' + (n ? C.prop : C.ok) + '">FIL KeyRock roll &le;20d: ' +
      (n ? n + " proposal" + (n > 1 ? "s" : "") : "no open proposals") +
      ' <span style="color:var(--muted)">· ' + esc(last.replace("T", " ").slice(5, 16)) + "</span></div>";
  }

  function renderTasks(st, counts) {
    $("agents-tasklist").innerHTML = ORDER.filter((n) => n in st.agents).map((n) => {
      const r = st.agents[n], s = state(r, counts[n] || 0);
      const meta = SCHEDULE[n] || { when: "", note: "" };
      const last = r ? esc(r.started_at.replace("T", " ").slice(5, 16)) : "";
      return '<div class="ag-task' + (selected === n ? " sel" : "") + '" style="--ag-c:' + s.c + '" data-show="' + n + '">' +
        '<span class="ag-dot"></span>' +
        '<span style="min-width:0;flex:1">' +
          '<span class="ag-task-n">' + esc(n) + '</span>' +
          '<span class="ag-task-w"> · ' + esc(meta.when) + '</span>' +
          '<div class="ag-task-w">' + esc(meta.note) + '</div>' +
          '<div class="ag-task-s" style="color:' + s.c + '">' + s.label +
            (last ? ' <span style="color:var(--muted)">· ' + last + '</span>' : "") + '</div>' +
          (n === "optimizer" ? keyrockRollLine() : "") +
        '</span>' +
        '<button class="btn-secondary ag-run" data-run="' + n + '">Run</button>' +
      '</div>' + (n === "optimizer" ? '<div id="agents-cpty-box"></div><div id="agents-roll-box"></div>' : "");
    }).join("");
    loadCptys();
    renderRoll();
  }

  // Roll sweep (12 Oct 2026): pick the legs to roll by days to expiry, untick
  // any to keep, choose the expiry to roll into, run. The legs are always
  // closed and the sweep finds the best replacement (agents roll-sweep).
  // G20 legs are never listed; only the sweep's counterparties are.
  const ROLL = { data: null, dte: 20, into: "", itm: false, sel: new Set(), open: false, busy: false, msg: "" };
  // Default "Roll into": the policy's target expiry, or (FIL) the first
  // month-end expiry after the ticked legs - the last listed expiry of its month.
  function rollDefaultInto(opts) {
    if (ROLL.data && ROLL.data.roll_into === "next_month_end") {
      const mon = (c) => String(c).slice(-5);              // "27NOV26" -> "NOV26"
      const lastOf = new Map();
      (ROLL.data.expiries || []).forEach((e) => lastOf.set(mon(e.code), e.code));   // sorted by DTE: last wins
      const pick = opts.find((e) => lastOf.get(mon(e.code)) === e.code);
      if (pick) return pick.code;
    }
    return (ROLL.data && ROLL.data.into) || "";
  }
  function rollLegs() {
    return ((ROLL.data && ROLL.data.legs) || []).filter((l) => !ROLL.itm || l.itm);
  }
  function renderRoll() {
    const box = $("agents-roll-box");
    if (!box) return;
    if (ROLL.data && ROLL.data.asset !== asset()) { ROLL.data = null; ROLL.sel = new Set(); ROLL.into = ""; }
    const legs = rollLegs();
    const picked = legs.filter((l) => ROLL.sel.has(l.id));
    const mtm = picked.reduce((a, l) => a + (l.mtm_usd || 0), 0);
    const exps = [...new Set(legs.map((l) => l.expiry))];
    const inp = 'style="width:auto;font-size:.66rem;padding:.08rem .25rem"';
    const btn = 'class="btn-secondary" style="width:auto;font-size:.62rem;padding:.12rem .4rem"';
    box.innerHTML = '<details id="agents-roll-details" style="margin:.1rem .4rem .45rem 1.4rem;font-size:.68rem"' + (ROLL.open ? " open" : "") + ">" +
      '<summary style="cursor:pointer;color:var(--muted)">' + esc(asset()) + " roll sweep" +
        (ROLL.data ? ": " + picked.length + " of " + legs.length + " legs ticked" : ": pick legs by days to expiry") + "</summary>" +
      '<div style="display:flex;flex-wrap:wrap;gap:.35rem;align-items:center;margin:.3rem 0">' +
        'DTE &le; <input id="agents-roll-dte" type="number" min="0" max="400" value="' + ROLL.dte + '" ' + inp + ' size="3">' +
        // Same maturities as Optimizer v4's target dropdown; legs only roll out.
        'Roll into <select id="agents-roll-into" ' + inp + ">" + (ROLL.data ? (() => {
          const last = legs.filter((l) => ROLL.sel.has(l.id)).reduce((m, l) => (l.dte > m ? l.dte : m), -1);
          const opts = (ROLL.data.expiries || []).filter((e) => e.dte > last);
          ROLL.auto = rollDefaultInto(opts);
          const cur = ROLL.into || ROLL.auto || "";
          if (cur && !opts.some((e) => e.code === cur)) opts.unshift({ code: cur, dte: null });
          return opts.map((e) => '<option value="' + esc(e.code) + '"' + (e.code === cur ? " selected" : "") + ">" +
            esc(e.code) + (e.dte != null ? " (" + e.dte + "d)" : "") + "</option>").join("");
        })() : '<option value="">Find legs first</option>') + "</select>" +
        '<label style="cursor:pointer"><input type="checkbox" id="agents-roll-itm"' + (ROLL.itm ? " checked" : "") + "> ITM only</label>" +
        "<button " + btn + ' id="btn-agents-roll-find">Find legs</button>' +
      "</div>" +
      (ROLL.data ? (legs.length ?
        '<div style="margin:.2rem 0">' + exps.map((e) => "<button " + btn + ' data-rollexp="' + esc(e) + '">' +
          esc(e) + " (" + legs.filter((l) => l.expiry === e).length + ")</button>").join(" ") +
          ' <span style="color:var(--muted)">click an expiry to tick / untick all its legs</span></div>' +
        '<div style="max-height:220px;overflow:auto"><table class="data-table" style="width:100%;font-size:.64rem"><thead><tr>' +
          "<th></th><th>Cpty</th><th>Leg</th><th>Expiry</th><th>DTE</th><th>Qty</th><th>ITM</th><th>MtM</th></tr></thead><tbody>" +
          legs.map((l) => '<tr><td><input type="checkbox" class="ag-roll-leg" value="' + l.id + '"' + (ROLL.sel.has(l.id) ? " checked" : "") + "></td>" +
            "<td>" + esc(l.counterparty) + "</td><td>" + esc(l.side || "") + " " + esc(l.opt) + " " + px(asset(), l.strike) + "</td><td>" +
            esc(l.expiry) + "</td><td>" + l.dte + "</td><td>" + Number(l.qty).toLocaleString() + "</td><td>" + (l.itm ? "yes" : "") +
            "</td><td>" + money(l.mtm_usd) + "</td></tr>").join("") + "</tbody></table></div>" +
        '<div style="margin:.3rem 0">' + picked.length + " legs, MtM " + money(mtm) + " &middot; counterparties " +
          esc((ROLL.data.counterparties || []).join(", ") || "all") + " &middot; never " + esc((ROLL.data.excluded || []).join(", ").toUpperCase()) + "</div>" +
        "<button " + btn + ' id="btn-agents-roll-run"' + (ROLL.busy || !picked.length ? " disabled" : "") + ">" +
          (ROLL.busy ? "Running&hellip; (4-6 min)" : "Run roll sweep") + "</button>"
        : '<div style="color:var(--muted)">No legs within ' + ROLL.dte + " days.</div>") : "") +
      (ROLL.msg ? ' <span style="color:var(--muted)">' + esc(ROLL.msg) + "</span>" : "") + "</details>";
    const d = $("agents-roll-details");
    d.addEventListener("toggle", () => { ROLL.open = d.open; });
    d.querySelectorAll(".ag-roll-leg").forEach((c) => c.addEventListener("change", () => {
      const id = Number(c.value); if (c.checked) ROLL.sel.add(id); else ROLL.sel.delete(id); renderRoll();
    }));
    $("agents-roll-itm").addEventListener("change", (e) => { ROLL.itm = e.target.checked; renderRoll(); });
    $("agents-roll-into").addEventListener("change", (e) => { ROLL.into = e.target.value; });
    $("agents-roll-dte").addEventListener("change", (e) => { ROLL.dte = Math.max(0, parseInt(e.target.value, 10) || 0); });
  }

  // Which counterparties the optimizer sweep may trade with, per asset. Saved
  // on the policy, so the scheduled sweeps use it too. Ticked = in the sweep.
  let CPTY = null;
  async function loadCptys() {
    const box = $("agents-cpty-box");
    if (!box) return;
    try { CPTY = await api("/api/agents/counterparties/" + asset()); }
    catch (e) { box.innerHTML = '<div class="ag-task-w" style="padding:.2rem .6rem">Counterparties: ' + esc(e.message) + "</div>"; return; }
    renderCptys();
  }
  function renderCptys(msg) {
    const box = $("agents-cpty-box");
    if (!box || !CPTY) return;
    const sel = new Set((CPTY.selected || []).map((c) => c.toLowerCase()));
    const on = (c) => !sel.size || sel.has(c.toLowerCase());
    const n = CPTY.available.filter(on).length;
    box.innerHTML = '<details style="margin:.1rem .4rem .4rem 1.4rem;font-size:.68rem"' + (msg ? " open" : "") + '>' +
      '<summary style="cursor:pointer;color:var(--muted)">' + esc(CPTY.asset) + " sweep counterparties: " +
        (sel.size ? n + " of " + CPTY.available.length : "all " + CPTY.available.length) + "</summary>" +
      '<div style="display:flex;flex-wrap:wrap;gap:.2rem .7rem;margin:.3rem 0">' +
        CPTY.available.map((c) => '<label style="white-space:nowrap;cursor:pointer"><input type="checkbox" class="ag-cpty" value="' +
          esc(c) + '"' + (on(c) ? " checked" : "") + "> " + esc(c) + "</label>").join("") + "</div>" +
      '<button class="btn-secondary" id="btn-agents-cpty-all" style="width:auto;font-size:.62rem;padding:.12rem .4rem">All</button> ' +
      '<button class="btn-secondary" id="btn-agents-cpty-save" style="width:auto;font-size:.62rem;padding:.12rem .4rem">Save</button>' +
      (msg ? ' <span style="color:var(--muted)">' + esc(msg) + "</span>" : "") + "</details>";
  }

  // A1-A5 and B1/B3 as the gate will actually apply them today. One table with
  // both books side by side rather than two stacks: the question this panel has
  // to answer at a glance is "what is still missing", and that only reads if
  // ETH and FIL sit on the same row.
  const MISSING = '<span style="color:#f59e0b">not set</span>';

  function renderStrategy(policies) {
    const assets = Object.keys(policies);
    const P = (a) => policies[a] || {};

    // Monday's rows are reference x (1 +/- step%), so they only exist once a
    // reference does. Showing the levels is the point of B1 - a percentage is
    // not something you can watch the tape against.
    const rowLevels = (a) => {
      const p = P(a), ref = p.reference_price, steps = p.row_steps_pct || [];
      if (!ref || !steps.length) {
        return steps.length ? '±' + steps.join("/") + "% <span style=\"color:#f59e0b\">(needs a reference)</span>"
                            : MISSING;
      }
      const down = steps.map((s) => px(a, ref * (1 - s / 100))).join("  ");
      const up = steps.map((s) => px(a, ref * (1 + s / 100))).join("  ");
      return '<span style="color:var(--muted)">↓</span> ' + down +
             '  <span style="color:var(--muted)">↑</span> ' + up;
    };

    const ROWS = [
      { sec: "A1 · the view" },
      { label: "View", v: (a) => esc(P(a).view || ""), miss: (a) => !P(a).view },
      { label: "Expected range, 90d",
        v: (a) => px(a, P(a).view_range_low) + " – " + px(a, P(a).view_range_high),
        miss: (a) => P(a).view_range_low == null || P(a).view_range_high == null },
      { label: "Right or wrong by", v: (a) => day(P(a).view_check_date),
        miss: (a) => !P(a).view_check_date },
      { label: "Upside target (view \"up\")", v: (a) => px(a, P(a).upside_target_price),
        miss: (a) => P(a).view === "up" && P(a).upside_target_price == null },
      { sec: "A2 · the floor" },
      { label: "Floor (only ever rises)", v: (a) => px(a, P(a).floor_price),
        miss: (a) => P(a).floor_price == null },
      { sec: "A3 · the limits" },
      { label: "Stop", v: (a) => px(a, P(a).stop_price), miss: (a) => P(a).stop_price == null },
      { label: "Stop: further loss", v: (a) => money(P(a).stop_loss_usd),
        miss: (a) => !P(a).stop_loss_usd },
      { label: "Book size", v: (a) => money(P(a).book_notional_usd),
        miss: (a) => !P(a).book_notional_usd },
      { label: "Single trade, Lucas alone", v: (a) => money(P(a).max_single_trade_usd),
        miss: (a) => !P(a).max_single_trade_usd },
      { label: "Cost per trade", v: (a) => money(P(a).max_cost_per_trade_usd),
        miss: (a) => !P(a).max_cost_per_trade_usd },
      { label: "Cost per month", v: (a) => money(P(a).max_cost_per_month_usd),
        miss: (a) => !P(a).max_cost_per_month_usd },
      { label: "Perp / forward cap", v: (a) => money(P(a).max_perp_notional_usd) +
          (P(a).perp_cap_full_delta ? " or full delta" : "") +
          (P(a).perp_venue ? ' <span style="color:var(--muted)">@' + esc(P(a).perp_venue) + "</span>" : ""),
        miss: (a) => !P(a).max_perp_notional_usd },
      { label: "Rolls", v: (a) => P(a).rolls_need_chris === false ? "Lucas, inside limits" : "Chris",
        miss: () => false },
      { label: "Funding budget, monthly", v: (a) => money(P(a).perp_funding_budget_month_usd),
        miss: (a) => !P(a).perp_funding_budget_month_usd },
      { label: "Counterparty universe",
        v: (a) => (P(a).allowed_counterparties || []).length + " named",
        miss: (a) => !(P(a).allowed_counterparties || []).length },
      { sec: "B1 · the levels" },
      { label: "Monday reference", v: (a) => px(a, P(a).reference_price) +
          (P(a).reference_set_on ? ' <span style="color:var(--muted)">' + day(P(a).reference_set_on) + "</span>" : ""),
        miss: (a) => P(a).reference_price == null },
      { label: "Target exposure (delta)", v: (a) => P(a).reference_delta == null ? ""
          : Number(P(a).reference_delta).toLocaleString(), miss: (a) => P(a).reference_delta == null },
      { label: "Rows", v: rowLevels, miss: () => false, wide: true },
      { sec: "Optimizer sweep" },
      { label: "Target profiles", v: (a) => {
          const g = ((P(a).optimizer || {}).target_grid || []);
          return g.length ? g.map((x) => esc(x === "parametric" ? "Agreed V" : x.replace(/\.csv$/i, ""))).join(" · ")
                          : '<span style="color:var(--muted)">Auto (agreed V + saved profiles)</span>';
        }, miss: () => false, wide: true },
      { sec: "B3 · how we deal" },
      { label: "Quote tolerance vs model", v: (a) => money(P(a).cost_tolerance_usd),
        miss: (a) => !P(a).cost_tolerance_usd },
      { label: "Optimizer reshape tolerance", v: (a) => money(P(a).reshape_tolerance_usd),
        miss: (a) => !P(a).reshape_tolerance_usd },
    ];

    // How much of the mandate is actually decided.
    const checks = ROWS.filter((r) => r.label && r.miss);
    const gaps = {};
    assets.forEach((a) => { gaps[a] = checks.filter((r) => r.miss(a)).length; });
    const summary = assets.map((a) => {
      const set = checks.length - gaps[a];
      const col = gaps[a] ? "#f59e0b" : "#10b981";
      return esc(a) + ' <span style="color:' + col + '">' + set + "/" + checks.length + " set</span>" +
        (P(a).is_example ? ' <span class="ag-ex">EXAMPLE</span>' : "");
    }).join('<span style="color:var(--muted)"> · </span>');

    $("agents-strategy").innerHTML =
      '<div style="font-size:.7rem;margin-bottom:.4rem">' + summary + "</div>" +
      '<table class="ag-strat"><thead><tr><th></th>' +
        assets.map((a) => "<th>" + esc(a) + "</th>").join("") + "</tr></thead><tbody>" +
      ROWS.map((r) => {
        if (r.sec) {
          return '<tr class="ag-strat-sec"><td colspan="' + (assets.length + 1) + '">' +
            esc(r.sec) + "</td></tr>";
        }
        return "<tr><td>" + esc(r.label) + "</td>" + assets.map((a) =>
          '<td' + (r.wide ? ' style="white-space:normal"' : "") + ">" +
          (r.miss && r.miss(a) ? MISSING : r.v(a)) + "</td>").join("") + "</tr>";
      }).join("") + "</tbody></table>";
  }

  // Morning open (B2, 09:00): the last morning-open run laid out like
  // "Strategy in force" - one column per asset - so the 09:00 check reads at a
  // glance: where spot is against the rows, the hedge, and what is waiting.
  async function renderMorning() {
    const box = $("agents-morning"), when = $("agents-morning-when");
    if (!box) return;
    let run = null;
    try { run = ((await api("/api/agents/runs?agent=morning-open&limit=1")).runs || [])[0] || null; }
    catch (e) { box.innerHTML = '<p style="color:var(--muted)">Could not load: ' + esc(e.message) + "</p>"; return; }
    let data = null;
    try { data = run ? (JSON.parse(run.data_json || "{}").data || null) : null; } catch (e) { data = null; }
    if (!run) { when.textContent = "No morning open has run yet."; box.innerHTML = ""; return; }
    const t = String(run.started_at || "").replace("T", " ").slice(0, 16);
    const today = new Date().toISOString().slice(0, 10) === String(run.started_at).slice(0, 10);
    when.innerHTML = "Last run " + esc(t) + " UTC" + (today ? "" : ' <span style="color:#f59e0b">- not today</span>') +
      (run.status !== "ok" ? ' <span style="color:#ef4444">(' + esc(run.status) + ")</span>" : "") +
      (run.delivered ? " · sent to Slack" : "");
    if (!data) {
      box.innerHTML = '<p style="color:var(--muted);font-size:.75rem;margin:0">This run predates the panel - ' +
        'press Run next to morning-open for a fresh one. Text:</p><pre style="white-space:pre-wrap;font-size:.7rem;margin:.3rem 0 0">' +
        esc(run.text || "") + "</pre>";
      return;
    }
    const assets = Object.keys(data).filter((k) => k !== "_all");
    const D = (a) => data[a] || {};
    const pct = (v) => v == null ? "" : ' <span style="color:var(--muted)">(' + (v >= 0 ? "+" : "") + Number(v).toFixed(1) + "%)</span>";
    const row = (a, r) => r ? esc(r.key) + " at " + px(a, r.price) + pct(r.pct) : "—";
    const near = (r) => r && Math.abs(r.pct) < 2 ? ' <span style="color:#f59e0b">close</span>' : "";
    const num = (v, dp) => v == null ? "—" : Number(v).toLocaleString(undefined, { maximumFractionDigits: dp || 0 });
    const ROWS = [
      { sec: "Book" },
      { label: "Spot", v: (a) => px(a, D(a).spot) },
      { label: "Mark (MTM)", v: (a) => money(D(a).mtm) },
      { label: "Delta", v: (a) => D(a).delta == null ? "—" : num(D(a).delta) + ' <span style="color:var(--muted)">' + money(D(a).delta_usd) + "</span>" },
      { label: "Theta / day", v: (a) => money(D(a).theta) },
      { label: "Vega", v: (a) => money(D(a).vega) },
      { sec: "B1 · the rows" },
      { label: "Reference", v: (a) => px(a, D(a).reference) },
      { label: "Next row down", v: (a) => row(a, D(a).row_down) + near(D(a).row_down) },
      { label: "Next row up", v: (a) => row(a, D(a).row_up) + near(D(a).row_up) },
      { label: "Fired this week", v: (a) => (D(a).fired || []).length ? esc(D(a).fired.join(", ")) : "none" },
      { label: "Stop", v: (a) => D(a).stop == null ? "—" : px(a, D(a).stop) + pct(D(a).stop_pct) +
          (D(a).stop_pct != null && D(a).stop_pct < 5 ? ' <span style="color:#ef4444">near</span>' : "") },
      { sec: "Hedge" },
      { label: "Perp", v: (a) => D(a).perp_usd == null ? "—" : num(D(a).perp_qty, 2) + " (" + money(D(a).perp_usd) + ")" +
          (D(a).perp_venue ? ' <span style="color:var(--muted)">@' + esc(D(a).perp_venue) + "</span>" : "") +
          (D(a).perp_error ? ' <span style="color:#ef4444">' + esc(D(a).perp_error) + "</span>" : "") },
      { label: "Funding, 30 days", v: (a) => money(D(a).funding_30d) },
      { label: "Forwards", v: (a) => !D(a).forward_qty ? "none" : num(D(a).forward_qty) + " (MTM " + money(D(a).forward_mtm) +
          ') <span style="color:var(--muted)">in Mark and Delta</span>' },
      { sec: "Today" },
      { label: "Sweep targets", wide: true, v: (a) => (D(a).targets || []).map(esc).join(" · ") +
          ' <span style="color:var(--muted)">(' + (D(a).targets_set ? "set" : "auto") + ")</span>" +
          ((D(a).targets_missing || []).length ? ' <span style="color:#ef4444">missing: ' + esc(D(a).targets_missing.join(", ")) + "</span>" : "") },
      { label: "Open proposals", v: (a) => { const o = D(a).open_proposals || {};
          return '<span style="color:#10b981">Lucas ' + (o.lucas || 0) + '</span> · <span style="color:#3b82f6">Chris ' +
            (o.chris || 0) + '</span> · <span style="color:#ef4444">Rejected ' + (o.rejected || 0) + "</span>"; } },
    ];
    const all = data._all || {};
    box.innerHTML = '<table class="ag-strat"><thead><tr><th></th>' + assets.map((a) => "<th>" + esc(a) + "</th>").join("") +
      "</tr></thead><tbody>" + ROWS.map((r) => r.sec
        ? '<tr class="ag-strat-sec"><td colspan="' + (assets.length + 1) + '">' + esc(r.sec) + "</td></tr>"
        : "<tr><td>" + esc(r.label) + "</td>" + assets.map((a) => "<td" + (r.wide ? ' style="white-space:normal"' : "") + ">" +
            (D(a).error ? '<span style="color:#ef4444">' + esc(D(a).error) + "</span>" : r.v(a)) + "</td>").join("") + "</tr>").join("") +
      '<tr class="ag-strat-sec"><td colspan="' + (assets.length + 1) + '">Desk</td></tr>' +
      "<tr><td>Resting orders</td><td colspan=\"" + assets.length + "\">" +
        (all.resting_orders == null ? '<span style="color:#f59e0b">unavailable ' + esc(all.orders_error || "") + "</span>" : all.resting_orders) + "</td></tr>" +
      "<tr><td>Margin shortfall (haircut)</td><td colspan=\"" + assets.length + "\">" +
        (all.shortfall == null ? "—" : (Number(all.shortfall) > 0 ? '<span style="color:#ef4444">' + money(all.shortfall) + "</span>" : money(all.shortfall))) +
        ' <span style="color:var(--muted)">liability ' + money(all.liability) + "</span></td></tr>" +
      "</tbody></table>";
  }

  // The Monday policy as a form rather than raw JSON, grouped the way the
  // manual is and captioned in its own words so the number being typed and the
  // rule it enforces sit next to each other.
  const POLICY_GROUPS = [
    { id: "A1", title: "A1 · The view",
      blurb: "One question decides everything else: do we believe this asset makes a big move in " +
             "the next three months? Written down on Monday with a date on it. It does not change " +
             "during the week because the price moved — only because the reasoning changed.",
      fields: [
        { k: "view", label: "The view", type: "select",
          opts: [["big_move", "Big move coming, direction unknown"], ["up", "Big move up"],
                 ["range", "Range-bound, nothing happens"]],
          help: "big_move keeps the current shape. up moves upside close to the money. " +
                "range means a smaller, closer, shorter-dated book — that is a reshape, not an adjustment." },
        { k: "view_range_low",  label: "Expected range low",  type: "num",
          help: "The price range we expect over 90 days." },
        { k: "view_range_high", label: "Expected range high", type: "num" },
        { k: "upside_target_price", label: "Upside target price", type: "num",
          help: "Under view \"up\" no proposal may make the book worse at +35%, +85% or this price." },
        { k: "view_check_date", label: "Say we were right by", type: "date",
          help: "The date by which we call the view right or wrong." },
        { k: "view_note", label: "Reasoning", type: "text",
          help: "Why. This is the line that has to change before the view does." },
      ] },
    { id: "A2", title: "A2 · The floor",
      blurb: "The floor only goes up. Once we raise the level below which the book cannot lose more, " +
             "it never comes back down — and a roll that lowers it is a roll down wearing different clothes.",
      fields: [
        { k: "floor_price", label: "Floor", type: "num",
          help: "Every proposal is tested against this. The gate rejects anything that lowers it." },
      ] },
    { id: "A3", title: "A3 · The limits",
      blurb: "Set by Chris, reviewed monthly. These are the boundaries execution operates inside — " +
             "nobody at the screen changes them.",
      fields: [
        { k: "stop_price", label: "Stop price", type: "num",
          help: "Where we de-risk regardless of view. At the stop we close; we do not roll." },
        { k: "stop_loss_usd", label: "Stop: further loss ($)", type: "num",
          help: "Or this much more loss against Monday's mark, whichever comes first." },
        { k: "book_notional_usd", label: "Book size ($)", type: "num",
          help: "The underlying notional the options sit against." },
        { k: "max_single_trade_usd", label: "Max single trade, Lucas alone ($)", type: "num",
          help: "Biggest position he can put on or take off without calling. Anything larger goes to the handover." },
        { k: "max_cost_per_trade_usd", label: "Max cost per trade ($)", type: "num",
          help: "Premium we can pay net, after what we sell." },
        { k: "max_cost_per_month_usd", label: "Max cost per month ($)", type: "num",
          help: "Everything paid net across the month. The line that stops a bad month becoming a bad quarter." },
        { k: "max_perp_notional_usd", label: "Max perp / forward ($)", type: "num",
          help: "The biggest linear hedge allowed at any time." },
        { k: "perp_cap_full_delta", label: "Perps up to full delta", type: "bool",
          help: "Yes: the perp cap and Lucas's single perp trade grow to the options book's delta ($) when that is larger." },
        { k: "perp_venue", label: "Perp venue", type: "text",
          help: "Where row perps trade, and where the hedge's collateral sits." },
        { k: "perp_funding_budget_month_usd", label: "Monthly funding budget ($)", type: "num",
          help: "What the hedge is allowed to cost us to carry. Empty = no budget set." },
        { k: "rolls_need_chris", label: "Rolls need Chris", type: "bool",
          help: "No: Lucas rolls alone inside size and cost limits. Shortening expiry or moving the strike at the same expiry stays rejected." },
        { k: "allowed_counterparties", label: "Counterparty universe", type: "list",
          help: "Comma-separated. Nothing outside this list without a conversation." },
      ] },
    { id: "B1", title: "B1 · The levels",
      blurb: "Monday's reference price populates every row. Until it is set, rows are inactive and " +
             "the row watcher has nothing to measure against.",
      fields: [
        { k: "reference_price", label: "Monday reference price", type: "num",
          help: "Spot at the point we set the week's rows." },
        { k: "reference_set_on", label: "Reference set on", type: "date" },
        { k: "reference_delta", label: "Target exposure (delta at reference)", type: "num",
          help: "Book delta at the reference — what execution steers back toward." },
        { k: "row_steps_pct", label: "Row steps (%)", type: "list",
          help: "Comma-separated, e.g. 10,20,30 for ETH or 15,30,45 for FIL. Each fires once a week." },
      ] },
    { id: "B3", title: "B3 · How we deal",
      blurb: "Price it ourselves first, two quotes minimum, quote the whole package never the legs.",
      fields: [
        { k: "cost_tolerance_usd", label: "Quote tolerance vs our model ($)", type: "num",
          help: "If the quote is wider than our number plus this, we do not trade. Also how much worse a row trade may make the floor / max loss." },
        { k: "reshape_tolerance_usd", label: "Optimizer reshape tolerance ($)", type: "num",
          help: "How much worse an optimizer reshape may make the book below the floor, at its worst loss, or on the upside (view up)." },
      ] },
    { id: "OPT", title: "Optimizer · target profiles for the sweep",
      blurb: "Pick the three targets the 09:30 and 16:00 sweeps test, before 09:00. Each is ranked " +
             "on its own and its best run becomes a proposal. Left on Auto, the sweep uses the agreed " +
             "V and then the saved profiles in name order. Save new profiles on the v4 page.",
      fields: [
        { k: "target_1", label: "Target 1 (default)", type: "target" },
        { k: "target_2", label: "Target 2", type: "target" },
        { k: "target_3", label: "Target 3", type: "target" },
      ] },
  ];

  // Saved target profiles per asset, for the sweep's target dropdowns.
  const TARGETS = {};
  async function loadTargets(a) {
    if (TARGETS[a]) return;
    try {
      const r = await api("/api/optimization/target-profiles?asset=" + encodeURIComponent(a));
      TARGETS[a] = (r.profiles || []).map((p) => p.file);
    } catch (e) { TARGETS[a] = []; }
    if (a === asset() && !$("agents-policy-form").contains(document.activeElement)) renderPolicyForm(POLICY);
  }

  function renderPolicyForm(pol) {
    const val = (k) => {
      const v = pol[k];
      if (v == null) return "";
      return Array.isArray(v) ? v.join(", ") : String(v);
    };
    $("agents-policy-form").innerHTML = POLICY_GROUPS.map((g) =>
      '<fieldset>' +
      '<legend>' + esc(g.title) + '</legend>' +
      '<p class="ag-blurb">' + esc(g.blurb) + '</p>' +
      '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:.45rem .9rem">' +
      g.fields.map((f) => {
        const id = "pol-" + f.k;
        let input;
        if (f.type === "target") {
          const i = +f.k.slice(-1) - 1;
          const cur = ((pol.optimizer || {}).target_grid || [])[i] || "";
          const files = TARGETS[asset()] || [];
          const opts = [["", "Auto"], ["parametric", "Agreed V (parametric)"]]
            .concat(files.map((x) => [x, x.replace(/\.csv$/i, "")]));
          if (cur && !opts.some((o) => o[0] === cur)) opts.push([cur, cur + " (not found)"]);
          input = '<select id="' + id + '" data-pk="' + f.k + '" data-pt="target">' +
            opts.map((o) => '<option value="' + esc(o[0]) + '"' + (o[0] === cur ? " selected" : "") + ">" +
              esc(o[1]) + "</option>").join("") + "</select>";
        } else if (f.type === "select" || f.type === "bool") {
          const opts = f.type === "bool" ? [["true", "Yes"], ["false", "No"]] : f.opts;
          input = '<select id="' + id + '" data-pk="' + f.k + '" data-pt="' + f.type + '">' +
            opts.map((o) => '<option value="' + o[0] + '"' +
              (val(f.k) === o[0] ? " selected" : "") + ">" + esc(o[1]) + "</option>").join("") + "</select>";
        } else {
          const t = f.type === "num" ? "number" : f.type === "date" ? "date" : "text";
          input = '<input id="' + id + '" data-pk="' + f.k + '" data-pt="' + f.type + '" type="' + t + '"' +
            (f.type === "num" ? ' step="any"' : "") +
            ' value="' + esc(val(f.k)) + '">';
        }
        return "<label><span>" + esc(f.label) + "</span>" + input +
          (f.help ? '<span class="ag-help">' + esc(f.help) + "</span>" : "") + "</label>";
      }).join("") + "</div></fieldset>").join("");
  }

  function readPolicyForm(base) {
    const out = { ...base };
    const targets = [];
    document.querySelectorAll("#agents-policy-form [data-pk]").forEach((el) => {
      const k = el.dataset.pk, t = el.dataset.pt, raw = el.value.trim();
      if (t === "target") {
        if (raw && !targets.includes(raw)) targets.push(raw);
      } else if (t === "num") {
        out[k] = raw === "" ? null : Number(raw);
      } else if (t === "list") {
        const parts = raw ? raw.split(",").map((x) => x.trim()).filter(Boolean) : [];
        out[k] = k === "row_steps_pct" ? parts.map(Number).filter((n) => !isNaN(n)) : parts;
      } else if (t === "bool") {
        out[k] = raw === "true";
      } else if (t === "date") {
        out[k] = raw || null;
      } else {
        out[k] = raw;
      }
    });
    // An empty list means Auto (the agreed V, then the saved profiles).
    out.optimizer = { ...(base.optimizer || {}), target_grid: targets };
    return out;
  }

  // The manual is a converted Word document: mostly prose, but its real content
  // is 14 tables (the view matrix, the limits, instrument-for-job, the day).
  // Dumped into a <pre> those read as pipe soup, so render them as tables.
  // Split on newlines without writing an escape sequence into this file:
  // earlier tooling kept turning a literal backslash-n into a real newline
  // and breaking the regex across lines.
  const NEWLINE = String.fromCharCode(10);
  const RE_CR = new RegExp(String.fromCharCode(13), "g");

  function mdToHtml(md) {
    const inline = (t) => esc(t)
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/(^|[^*])\*([^*]+)\*/g, "$1<em>$2</em>")
      .replace(/`([^`]+)`/g, "<code>$1</code>");
    const lines = String(md).replace(RE_CR, "").split(NEWLINE);
    const out = [];
    let i = 0, list = null;
    const closeList = () => { if (list) { out.push("</" + list + ">"); list = null; } };

    while (i < lines.length) {
      const ln = lines[i];

      // table: a header row, a --- separator, then body rows
      if (/^\s*\|/.test(ln) && i + 1 < lines.length && /^\s*\|[\s|:-]+\|\s*$/.test(lines[i + 1])) {
        closeList();
        const cells = (r) => r.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
        const head = cells(ln);
        i += 2;
        const body = [];
        while (i < lines.length && /^\s*\|/.test(lines[i])) { body.push(cells(lines[i])); i++; }
        out.push('<table class="ag-md-t"><thead><tr>' +
          head.map((c) => "<th>" + inline(c) + "</th>").join("") + "</tr></thead><tbody>" +
          body.map((r) => "<tr>" + r.map((c) => "<td>" + inline(c) + "</td>").join("") + "</tr>").join("") +
          "</tbody></table>");
        continue;
      }

      const h = ln.match(/^(#{1,6})\s+(.*)$/);
      if (h) { closeList(); out.push("<h" + h[1].length + ">" + inline(h[2].replace(/\*\*/g, "")) +
                                     "</h" + h[1].length + ">"); i++; continue; }

      const li = ln.match(/^\s*[-*]\s+(.*)$/);
      if (li) {
        if (list !== "ul") { closeList(); out.push("<ul>"); list = "ul"; }
        out.push("<li>" + inline(li[1]) + "</li>"); i++; continue;
      }

      if (!ln.trim()) { closeList(); i++; continue; }

      closeList();
      const buf = [];
      while (i < lines.length && lines[i].trim() && !/^\s*\|/.test(lines[i]) &&
             !/^#{1,6}\s/.test(lines[i]) && !/^\s*[-*]\s/.test(lines[i])) { buf.push(lines[i]); i++; }
      out.push("<p>" + inline(buf.join(" ")) + "</p>");
    }
    closeList();
    return out.join("");
  }

  function legLine(l) {
    const isOpt = (l.kind || "option") === "option";
    // Direction lives in `side`; show the quantity as a magnitude so a short
    // leg doesn't read as "Sell ... x-499". Expiries arrive both as a date and
    // as a full timestamp — show the date either way.
    const q = Math.abs(Number(l.qty));
    return esc(l.side || "") + " " + esc(l.opt || "") +
      (isOpt ? " " + esc(l.strike) : "") +
      (isOpt && l.expiry ? " " + esc(String(l.expiry).slice(0, 10)) : "") +
      " ×" + (isFinite(q) ? q.toLocaleString() : esc(l.qty)) +
      (l.counterparty ? ' <span style="color:var(--muted)">@' + esc(l.counterparty) + "</span>" : "") +
      (isOpt ? "" : ' <span style="color:var(--muted)">(perp — A4: direction only)</span>');
  }

  // The manual's rule codes in plain words, for "why was this rejected".
  const RULES = {
    "A1": "the view", "A2": "the floor", "A3": "the limits", "A4": "which instrument",
    "A5": "rolls", "B1": "the weekly rows", "B2": "kill switch", "B2a": "two-curve check",
    "B2b": "the handover", "B3": "how we deal",
  };
  const ruleWords = (txt) => {
    const m = String(txt).match(/\((A\d|B\d[ab]?)[^)]*\)\s*\.?$/);
    return m && RULES[m[1]] ? " <span style=\"color:var(--muted)\">— " + m[1] + " " + RULES[m[1]] + "</span>" : "";
  };
  let PFILTER = "all", PALL = false;
  const PTOP = 5;

  function whyBlock(p) {
    const g = (p.proposal || {}).gate || {};
    let rej = g.rejected_by, chris = g.needs_chris;
    if (!rej && !chris) {                       // proposals made before the split was stored
      rej = p.route === "rejected" ? (p.reasons || []) : [];
      chris = p.route === "rejected" ? [] : (p.route === "lucas" ? [] : (p.reasons || []));
    }
    const failed = (g.checks || []).filter((c) => c.ok === false);
    let h = "";
    if (rej && rej.length) {
      h += '<div style="font-size:.68rem;line-height:1.4;margin:.2rem 0 .3rem;padding:.3rem .45rem;border-radius:4px;' +
        'background:rgba(239,68,68,.1);border:1px solid rgba(239,68,68,.35)">' +
        '<b style="color:#ef4444">Why it was rejected</b><br>' +
        rej.map((r) => "✕ " + esc(r) + ruleWords(r)).join("<br>") +
        (failed.length ? '<div style="color:var(--muted);margin-top:.2rem">Checks that failed: ' +
          failed.map((c) => esc(c.check) + " (" + esc(c.note) + ")").join("; ") + "</div>" : "") +
        "</div>";
    }
    if (chris && chris.length) {
      h += '<div style="font-size:.65rem;line-height:1.35;color:#3b82f6;margin-bottom:.3rem">' +
        "<b>" + (rej && rej.length ? "Would also need Chris" : "Needs Chris") + "</b><br>" +
        chris.map((r) => "• " + esc(r) + ruleWords(r)).join("<br>") + "</div>";
    }
    return h;
  }

  // Which target profile (and P&L horizon) a proposal was computed against.
  function propTarget(p) {
    const pr = p.proposal || {};
    let name = (pr.target && pr.target.name) || null;
    if (!name) { const m = String(p.summary || "").match(/\|\s*target\s+([^|]+?)\s*(\||$)/); if (m) name = m[1]; }
    if (!name && pr.v4_params) name = pr.v4_params.target_profile_file ? pr.v4_params.target_profile_file.replace(/\.csv$/i, "") : "parametric V";
    return { name, days: pr.judged_on_days };
  }
  // Which target profile a proposal was fitted to, spelled out (12 Oct 2026):
  // the parametric V with its max loss and breakevens at the run's spot, or
  // the saved curve's name; row and manual trades say they have none.
  function targetChip(p) {
    const rl = (p.proposal || {}).roll;
    const rollTag = rl ? '<div style="margin:.1rem 0"><span class="ag-chip" style="background:rgba(245,158,11,.18);color:#f59e0b">ROLL ' +
      ((rl.ids || []).length) + " legs " + esc((rl.expiries || []).join(", ")) + " &rarr; " + esc(rl.into || "") + "</span></div>" : "";
    return rollTag + targetBox(p);
  }
  function targetBox(p) {
    const pr = p.proposal || {}, t = propTarget(p), vp = pr.v4_params || {};
    const box = (inner, col) => '<div style="font-size:.66rem;line-height:1.4;margin:.1rem 0 .25rem;padding:.25rem .45rem;' +
      "border-radius:4px;background:" + col + "1a;border-left:2px solid " + col + '">' + inner + "</div>";
    const judged = (t.days ? " · judged at T+" + t.days + "d" : "") + (vp.target_expiry ? " on " + esc(vp.target_expiry) : "");
    if (pr.roll_baseline) {
      return box("<b>Target profile:</b> none - like-for-like roll baseline: every leg into " + esc((pr.roll || {}).into || "") +
        " at the same counterparty, strike and size, so the optimizer's rolls have a yardstick.", "#f59e0b");
    }
    if (p.agent === "row_watcher" || pr.source === "row") {
      return box('<b>Target profile:</b> none - row trade, sized by the B1 row rule' +
        (pr.row_key ? " (row " + esc(pr.row_key) + ")" : "") + ".", "#94a3b8");
    }
    if (!t.name) return box("<b>Target profile:</b> not recorded on this proposal.", "#94a3b8");
    const file = (pr.target && pr.target.file) || vp.target_profile_file || null;
    const S = Number(pr.spot) || null;
    if (!file && vp.parametric_trough_payoff != null) {
      const dn = Number(vp.parametric_low_floor_ratio), up = Number(vp.parametric_high_plateau_ratio);
      const be = (r) => S ? px(p.asset, Math.round(S * r * 10000) / 10000) : "—";
      return box('<b style="color:#a855f7">Target profile: parametric V</b> (' + esc(t.name) + ")" + judged + "<br>" +
        "Max loss −" + money(Math.abs(Number(vp.parametric_trough_payoff))) + " at spot" + (S ? " " + px(p.asset, S) : "") +
        "; breaks even at " + be(1 - dn) + " (−" + Math.round(dn * 100) + "%) and " + be(1 + up) +
        " (+" + Math.round(up * 100) + "%); straight lines between.", "#a855f7");
    }
    if (!file && /^(V |parametric)/i.test(t.name)) {     // older proposals: name only
      return box('<b style="color:#a855f7">Target profile: parametric V</b> (' + esc(t.name) + ")" + judged, "#a855f7");
    }
    return box('<b style="color:#a855f7">Target profile: saved curve "' + esc(t.name) + '"</b>' + judged +
      (file ? '<br><span style="color:var(--muted)">File ' + esc(file) +
        " - Validate in v4 loads this curve; it is in v4's Target list.</span>" : ""), "#a855f7");
  }

  // The agent's own pricing of the trade (agents/validate.py): what the
  // Pricing tab would show, plus the floor and max-loss tests.
  function pricingBlock(p) {
    const v = (p.proposal || {}).validation;
    if (!v) return '<div style="font-size:.64rem;color:#f59e0b;margin:.15rem 0">Not priced by the agent (made before validation existed).</div>';
    if (v.net_premium_usd == null) {
      return '<div style="font-size:.64rem;color:#ef4444;margin:.15rem 0">' +
        (v.findings || []).map((f) => esc(f[1])).join("<br>") + "</div>";
    }
    const sgn = (x) => x == null ? "—" : (x < 0 ? "-" : "+") + money(Math.abs(x));
    const H = v.horizon_days;
    const cell = (k, val, col) => '<div><span style="color:var(--muted)">' + k + '</span><br><b' +
      (col ? ' style="color:' + col + '"' : "") + ">" + val + "</b></div>";
    const red = (x) => x != null && x < 0 ? "#ef4444" : null;
    return '<div style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:.2rem .5rem;font-size:.64rem;' +
      'margin:.25rem 0;padding:.3rem .4rem;border-radius:4px;background:rgba(148,163,184,.07)">' +
      cell("Net premium", v.net_premium_usd > 0 ? "pay " + money(v.net_premium_usd) : "receive " + money(-v.net_premium_usd)) +
      cell("Dealing cost", money(v.dealing_cost_usd)) +
      cell("Cost to run", money(v.cost_to_run_usd)) +
      cell("P&L at spot, now", sgn(v.pnl_at_spot_now_usd), red(v.pnl_at_spot_now_usd)) +
      cell("P&L at spot, T+" + H + "d", sgn(v.pnl_at_spot_horizon_usd), red(v.pnl_at_spot_horizon_usd)) +
      cell("Floor " + (v.floor != null ? px(p.asset, v.floor) : ""), sgn(v.floor_worst_change_usd), red(v.floor_worst_change_usd)) +
      (v.range_low != null ? cell("Range " + px(p.asset, v.range_low) + "-" + px(p.asset, v.range_high) + " avg / worst",
        sgn(v.range_avg_change_usd) + " / " + sgn(v.range_worst_change_usd), red(v.range_worst_change_usd)) : "") +
      (v.worst_before_usd != null ? '<div style="grid-column:1/-1"><span style="color:var(--muted)">Worst loss, floor to +85%, T+' + H +
        "d:</span> " + money(v.worst_before_usd) + " → <b" + (v.worst_after_usd < v.worst_before_usd ? ' style="color:#ef4444"' : "") + ">" +
        money(v.worst_after_usd) + '</b> <span style="color:var(--muted)">(approved ' + money(v.max_loss_limit_usd) + ")</span></div>" : "") +
      "</div>";
  }

  function renderProposals() {
    // Starred proposals (14 Oct 2026) leave the route filters for "Selected",
    // whatever their status, and new sweeps never supersede them.
    const starred = mine().filter((p) => p.starred);
    const live = mine().filter((p) => p.status === "open" && !p.starred);
    const n = (r) => r === "starred" ? starred.length : live.filter((p) => r === "all" || p.route === r ||
      (r === "chris" && p.route === "lucas_tell_chris")).length;
    const chip = (r, label, col) => '<button class="btn-secondary" data-pfilter="' + r + '" style="width:auto;' +
      "font-size:.64rem;padding:.12rem .45rem;" + (PFILTER === r ? "border-color:" + col + ";color:" + col + ";font-weight:600" : "") +
      '">' + label + " " + n(r) + "</button>";
    const bar = '<div style="display:flex;gap:.3rem;flex-wrap:wrap;margin-bottom:.45rem">' +
      chip("all", "All", "#94a3b8") + chip("rejected", "Rejected", "#ef4444") +
      chip("chris", "Chris", "#3b82f6") + chip("lucas", "Lucas", "#10b981") +
      chip("starred", "&#9733; Selected", "#eab308") + "</div>";
    const shown = PFILTER === "starred" ? starred : live.filter((p) => PFILTER === "all" || p.route === PFILTER ||
      (PFILTER === "chris" && p.route === "lucas_tell_chris"));
    if (!shown.length) {
      $("agents-props").innerHTML = bar + '<p style="color:var(--muted);font-size:.8rem;margin:0">' +
        (PFILTER === "starred" ? "Nothing selected yet - click the &#9734; on a proposal to keep it here."
          : live.length ? "Nothing in this filter." : "No open proposals.") + "</p>";
      return;
    }
    const card = (p) => {
      const col = p.route === "rejected" ? "#ef4444" : p.route === "lucas" ? "#10b981" : "#3b82f6";
      const legs = (p.proposal || {}).legs || [];
      const nOpt = legs.filter((l) => (l.kind || "option") === "option").length;
      return '<div style="border-left:2px solid ' + col + ';background:rgba(148,163,184,.05);border-radius:5px;padding:.4rem .55rem;min-width:0">' +
        '<div style="display:flex;gap:.45rem;align-items:baseline;flex-wrap:wrap">' +
          '<span class="ag-chip" style="background:' + col + '22;color:' + col + '">' + esc(p.route.toUpperCase()) + '</span>' +
          '<b style="font-size:.74rem">#' + p.id + " " + esc(p.asset) + '</b>' +
          '<span style="color:var(--muted);font-size:.65rem">' + esc(p.agent) + " · " +
            esc(p.created_at.slice(5, 16).replace("T", " ")) + " · " + esc(p.kind || "") +
            (p.status !== "open" ? " · " + esc(p.status) : "") + '</span>' +
          '<button data-star="' + p.id + '" title="' + (p.starred ? "Remove from Selected" : "Keep in Selected") + '" ' +
            'style="margin-left:auto;background:none;border:none;cursor:pointer;font-size:1rem;line-height:1;padding:0;color:' +
            (p.starred ? "#eab308" : "var(--muted)") + '">' + (p.starred ? "&#9733;" : "&#9734;") + "</button>" +
        '</div>' +
        '<div style="margin:.2rem 0 0">' + targetChip(p) + '</div>' +
        pricingBlock(p) +
        '<div style="font-size:.72rem;margin:.2rem 0">' + esc(p.summary) + '</div>' +
        (legs.length ? '<div style="font-size:.66rem;line-height:1.4;margin:.15rem 0 .3rem">' +
          legs.map((l) => "• " + legLine(l)).join("<br>") + '</div>' : "") +
        whyBlock(p) +
        '<div style="display:flex;gap:.3rem;flex-wrap:wrap">' +
          '<button class="btn-secondary" style="width:auto;font-size:.64rem;padding:.15rem .4rem" data-price="' + p.id + '"' +
            (nOpt ? "" : " disabled") + '>Price it (B3)</button>' +
          '<button class="btn-secondary" style="width:auto;font-size:.64rem;padding:.15rem .4rem" data-v4="' + p.id + '">Validate in v4</button>' +
          '<button class="btn-secondary" style="width:auto;font-size:.64rem;padding:.15rem .4rem" data-decide="' + p.id + '" data-status="executed">Executed</button>' +
          '<button class="btn-secondary" style="width:auto;font-size:.64rem;padding:.15rem .4rem" data-decide="' + p.id + '" data-status="declined">Decline</button>' +
        '</div>' +
      '</div>';
    };
    // Live proposals side by side; rejected ones folded underneath (full reasons in the Gate log).
    const grid = (xs) => '<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:.45rem">' +
      xs.map(card).join("") + "</div>";
    // Only the top PTOP: actionable first (Lucas, then Chris), newest first.
    const order = (p) => p.route === "lucas" || p.route === "lucas_tell_chris" ? 0 : p.route === "chris" ? 1 : 2;
    // Within a route: newest sweep first, then the sweep's own rank.
    const rk = (p) => (p.proposal || {}).sweep_rank || 99;
    const ranked = shown.slice().sort((a, b) => order(a) - order(b) ||
      String(b.created_at).slice(0, 16).localeCompare(String(a.created_at).slice(0, 16)) || rk(a) - rk(b) || b.id - a.id);
    const top = PALL ? ranked : ranked.slice(0, PTOP);
    const more = ranked.length - top.length;
    const toggle = ranked.length > PTOP ? '<button class="btn-secondary" data-pall="1" style="width:auto;font-size:.64rem;' +
      'padding:.12rem .45rem;margin-top:.45rem">' + (PALL ? "− Top " + PTOP + " only" : "+ Show " + more + " more") + "</button>" : "";
    const live2 = top.filter((p) => p.route !== "rejected"), rej = top.filter((p) => p.route === "rejected");
    // The sweep's top runs that did not qualify stay in view, best first, each
    // with why - open them in v4 / Pricing from the card.
    $("agents-props").innerHTML = bar + (live2.length ? grid(live2) : "") +
      (rej.length ? '<div style="margin:.55rem 0 .3rem;font-size:.72rem;color:#ef4444;font-weight:600">Did not qualify (' +
          rej.length + ") - top runs, best first, with why</div>" + grid(rej) : "") + toggle;
  }

  // Gate log: every proposal the agents made, split by what the gate said,
  // with the justification on each line - why it was approved, why Chris, or
  // which rule it broke.
  let GTAB = "approved", GAGENT = "", GPERIOD = "today";
  const GROUTES = { approved: ["lucas", "lucas_tell_chris"], chris: ["chris"], rejected: ["rejected"] };

  function gateWhy(p) {
    const g = (p.proposal || {}).gate || {};
    const list = (xs, mark) => (xs || []).map((r) => mark + " " + esc(r) + ruleWords(r)).join("<br>");
    if (p.route === "rejected") {
      const rej = g.rejected_by || p.reasons || [];
      const fails = (g.checks || []).filter((c) => c.ok === false);
      return '<span style="color:#ef4444">' + list(rej, "✕") + "</span>" +
        (fails.length ? '<div style="color:var(--muted)">failed: ' +
          fails.map((c) => esc(c.check) + " - " + esc(c.note)).join("; ") + "</div>" : "");
    }
    if (p.route === "chris") return '<span style="color:#3b82f6">' + list(g.needs_chris || p.reasons, "•") + "</span>";
    // Approved: say what it passed, not just "inside mandate".
    const keep = ["instrument", "size", "cost", "floor", "roll", "perp caps", "stop"];
    const ok = (g.checks || []).filter((c) => c.ok && keep.includes(c.check));
    return '<span style="color:#10b981">' + (p.route === "lucas_tell_chris" ? "Lucas acts, tells Chris the same day (B1)" :
      "Inside Lucas's mandate") + "</span>" +
      (ok.length ? '<div style="color:var(--muted)">' + ok.map((c) => esc(c.check) + ": " + esc(c.note)).join("; ") + "</div>" : "");
  }

  function renderGateLog() {
    const box = $("agents-gatelog");
    if (!box) return;
    const now = new Date();
    const monday = new Date(now); monday.setUTCDate(now.getUTCDate() - ((now.getUTCDay() + 6) % 7));
    const since = GPERIOD === "today" ? now.toISOString().slice(0, 10)
      : GPERIOD === "week" ? monday.toISOString().slice(0, 10) : "";
    const inScope = mine().filter((p) => (!since || String(p.created_at) >= since) &&
      (!GAGENT || p.agent === GAGENT));
    const count = (k) => k === "all" ? inScope.length : inScope.filter((p) => GROUTES[k].includes(p.route)).length;
    const rows = inScope.filter((p) => GTAB === "all" || GROUTES[GTAB].includes(p.route));
    const tab = (k, label, col) => '<button class="btn-secondary" data-gtab="' + k + '" style="width:auto;font-size:.68rem;' +
      "padding:.2rem .55rem;" + (GTAB === k ? "border-color:" + col + ";color:" + col + ";font-weight:600" : "") + '">' +
      label + " " + count(k) + "</button>";
    const agents = [...new Set(mine().map((p) => p.agent))].sort();
    const sel = (id, cur, opts) => '<select id="' + id + '" style="width:auto;font-size:.68rem;padding:.1rem .3rem">' +
      opts.map((o) => '<option value="' + esc(o[0]) + '"' + (o[0] === cur ? " selected" : "") + ">" + esc(o[1]) + "</option>").join("") + "</select>";
    const legsShort = (p) => ((p.proposal || {}).legs || []).filter((l) => !/BOX/i.test(String(l.strategy || "")))
      .slice(0, 6).map((l) => legLine(l)).join("<br>");
    const route = (r) => { const c = r === "rejected" ? "#ef4444" : r === "chris" ? "#3b82f6" : "#10b981";
      return '<span class="ag-chip" style="background:' + c + '22;color:' + c + '">' + esc(String(r).replace(/_/g, " ").toUpperCase()) + "</span>"; };
    box.innerHTML =
      '<div style="display:flex;gap:.35rem;flex-wrap:wrap;align-items:center;margin-bottom:.5rem">' +
        tab("approved", "Approved", "#10b981") + tab("chris", "Needs Chris", "#3b82f6") +
        tab("rejected", "Rejected", "#ef4444") + tab("all", "All", "#94a3b8") +
        '<span style="flex:1"></span>' +
        sel("agents-gl-agent", GAGENT, [["", "All agents"]].concat(agents.map((a) => [a, a]))) +
        sel("agents-gl-period", GPERIOD, [["today", "Today"], ["week", "This week"], ["all", "All"]]) +
      "</div>" +
      (rows.length ? '<div style="overflow:auto"><table class="data-table" style="width:100%;font-size:.7rem"><thead><tr>' +
        "<th>When (UTC)</th><th>#</th><th>Asset</th><th>Agent</th><th>Trade</th><th>Agent's pricing</th><th>Gate</th>" +
        "<th>Justification</th><th>Status</th><th></th></tr></thead><tbody>" +
        rows.map((p) => { const nc = (p.proposal || {}).net_cost_usd;
          return "<tr><td style=\"white-space:nowrap\">" + esc(String(p.created_at).slice(5, 16).replace("T", " ")) + "</td><td>" + p.id +
            "</td><td>" + esc(p.asset) + "</td><td>" + esc(p.agent) + " · " + esc(p.kind || "") +
            '</td><td style="min-width:16rem"><div>' + targetChip(p) + '</div><div>' + esc(p.summary) + '</div><div style="color:var(--muted);font-size:.64rem">' + legsShort(p) + "</div>" +
            '</td><td style="min-width:15rem">' + pricingBlock(p) +
            "</td><td>" + route(p.route) + '</td><td style="min-width:18rem;line-height:1.35">' + gateWhy(p) +
            "</td><td>" + esc(p.status) + (p.decided_by ? ' <span style="color:var(--muted)">' + esc(p.decided_by) + "</span>" : "") +
            '</td><td>' + loadBtns(p) + "</td></tr>";
        }).join("") + "</tbody></table></div>"
        : '<p style="color:var(--muted);font-size:.78rem;margin:0">Nothing here for this filter.</p>');
    $("agents-gl-agent").onchange = (e) => { GAGENT = e.target.value; renderGateLog(); };
    $("agents-gl-period").onchange = (e) => { GPERIOD = e.target.value; renderGateLog(); };
  }

  // v4 / Pricing buttons for any proposal row (rejected ones included).
  function loadBtns(p) {
    const nOpt = (((p.proposal || {}).legs) || []).filter((l) => (l.kind || "option") === "option").length;
    const b = 'class="btn-secondary" style="width:auto;font-size:.62rem;padding:.12rem .35rem;margin:0 .15rem .15rem 0"';
    return '<span style="white-space:nowrap"><button ' + b + ' data-v4="' + p.id + '">v4</button>' +
      "<button " + b + ' data-price="' + p.id + '"' + (nOpt ? "" : " disabled") + ">Pricing</button></span>";
  }

  // Run text with every "proposal #N" turned into its v4 / Pricing buttons.
  function setOutput(text) {
    const byId = {};
    PROPS.forEach((p) => { byId[p.id] = p; });
    $("agents-output").innerHTML = esc(text || "").replace(/proposal #(\d+)/g, (m, id) =>
      byId[id] ? "proposal #" + id + " " + loadBtns(byId[id]) : m);
  }

  function renderDecisions() {
    // Superseded = replaced by a newer sweep, not a decision anyone took.
    const done = mine().filter((p) => p.status !== "open" && p.status !== "superseded");
    if (!done.length) {
      $("agents-decisions").innerHTML = '<p style="color:var(--muted);font-size:.8rem;margin:0">Nothing decided yet.</p>';
      return;
    }
    $("agents-decisions").innerHTML =
      '<table class="data-table" style="width:100%"><thead><tr><th>When</th><th>#</th><th>Asset</th>' +
      '<th>What</th><th>Route</th><th>Why (the gate)</th><th>Agent&rsquo;s pricing</th><th>Outcome</th><th>By</th><th>Load</th></tr></thead><tbody>' +
      done.map((p) => {
        const col = p.status === "rejected" ? "#f59e0b"
          : p.status === "executed" ? "#10b981" : "#94a3b8";
        return "<tr><td>" + esc(p.created_at.slice(5, 16).replace("T", " ")) + "</td><td>" + p.id +
          "</td><td>" + esc(p.asset) + '</td><td style="font-size:.74rem"><div>' + targetChip(p) + "</div>" + esc(p.summary) +
          "</td><td>" + esc(p.route.toUpperCase()) + '</td><td style="min-width:16rem;font-size:.68rem;line-height:1.35">' +
          gateWhy(p) + '</td><td style="min-width:14rem">' + pricingBlock(p) + '</td><td style="color:' + col +
          ';font-weight:600">' + esc(p.status) + "</td><td>" + esc(p.decided_by || "gate") + "</td><td>" + loadBtns(p) + "</td></tr>";
      }).join("") + "</tbody></table>";
  }

  // Every card folds with +/−, so the screen shows only what is being worked
  // on. What is folded is remembered per browser; by default only the
  // proposals and the timetable are open.
  const FOLD_KEY = "agents-folded";
  const FOLD_DEFAULT = ["strategy", "morning", "gatelog", "note", "decisions", "policy"];

  function folded() {
    try {
      const v = JSON.parse(localStorage.getItem(FOLD_KEY));
      return Array.isArray(v) ? v : FOLD_DEFAULT;
    } catch (e) { return FOLD_DEFAULT; }
  }

  function applyFolds() {
    const f = folded();
    document.querySelectorAll("#page-agents section[data-fold-id]").forEach((sec) => {
      const shut = f.includes(sec.dataset.foldId);
      sec.classList.toggle("ag-folded", shut);
      const b = sec.querySelector(":scope > .ag-head > [data-fold]");
      if (b) { b.textContent = shut ? "+" : "−"; b.title = shut ? "Open" : "Close"; }
    });
  }

  function setupFolds() {
    document.querySelectorAll("#page-agents section[data-fold-id]").forEach((sec) => {
      if (sec.querySelector(":scope > .ag-head")) return;
      let head = sec.firstElementChild;
      if (head.tagName === "H3") {
        const wrap = document.createElement("div");
        sec.insertBefore(wrap, head);
        wrap.appendChild(head);
        head = wrap;
      }
      head.classList.add("ag-head");
      const b = document.createElement("button");
      b.className = "btn-secondary ag-fold";
      b.dataset.fold = "1";
      head.appendChild(b);
    });
    applyFolds();
  }

  function toggleFold(sec) {
    if (!sec) return;
    const id = sec.dataset.foldId, f = folded().filter((x) => x !== id);
    if (!sec.classList.contains("ag-folded")) f.push(id);
    localStorage.setItem(FOLD_KEY, JSON.stringify(f));
    applyFolds();
  }

  async function load() {
    setupFolds();
    try {
      const st = await api("/api/agents/status");
      const kill = st.kill_switch === "on";
      $("agents-kill-state").textContent = kill ? "KILL SWITCH ON" : "Agents live (shadow)";
      $("btn-agents-kill").textContent = kill ? "Turn agents back on" : "Kill switch";

      const warn = [];
      Object.keys(st.policies).forEach((a) => {
        const p = st.policies[a];
        if (p.is_example) warn.push(a + " is on the manual's example limits");
        if (!p.reference_price) warn.push(a + " has no Monday reference");
      });
      Object.keys(st.curves_frozen).forEach((a) => {
        if (st.curves_frozen[a] === "on") warn.push(a + " curves disagree: trading frozen (B2a)");
      });
      $("agents-warn").style.display = warn.length ? "" : "none";
      $("agents-warn").textContent = warn.join(" · ");
      const badge = $("nav-badge-agents");
      if (badge) badge.textContent = st.open_proposals || "";

      PROPS = (await api("/api/agents/proposals?limit=400")).proposals || [];
      const counts = {};
      mine().filter((p) => p.status === "open").forEach((p) => {
        counts[p.agent] = (counts[p.agent] || 0) + 1;
      });

      renderTasks(st, counts);
      renderStrategy(st.policies);
      renderMorning();
      renderProposals();
      renderDecisions();
      renderGateLog();

      $("agents-policy-asset").textContent = asset();
      POLICY = st.policies[asset()] || {};
      $("agents-policy-example").style.display = POLICY.is_example ? "" : "none";
      // Don't clobber half-typed edits: only repaint when nothing here has focus.
      if (!$("agents-policy-form").contains(document.activeElement) &&
          document.activeElement !== $("agents-policy-json")) {
        renderPolicyForm(POLICY);
        $("agents-policy-json").value = JSON.stringify(POLICY, null, 2);
      }
      loadTargets(asset());
    } catch (e) {
      $("agents-warn").style.display = "";
      $("agents-warn").textContent = "Agents API: " + e.message;
    }
  }

  async function show(name) {
    selected = name;
    const nodes = document.querySelectorAll(".ag-task");
    for (let i = 0; i < nodes.length; i++) {
      nodes[i].classList.toggle("sel", nodes[i].dataset.show === name);
    }
    $("agents-output-name").textContent = "— " + name;
    $("agents-output").textContent = "Loading…";
    try {
      const r = (await api("/api/agents/runs?agent=" + encodeURIComponent(name) + "&limit=1")).runs[0];
      setOutput(r ? r.text : "No runs yet.");
    } catch (e) {
      $("agents-output").textContent = "Could not load: " + e.message;
    }
  }

  const MON = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
               "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"];

  // The optimizer emits ISO expiries ("2026-12-25", sometimes with a time);
  // Pricing keys its vol smiles by Deribit code ("25DEC26") and looks them up
  // with an exact string match. Handing it the ISO form matches nothing and
  // cannot be bracketed either, which is the
  //   "Cannot price expiry 2026-12-25 - no vol smile data available"
  // alert. Convert, and prefer a code already on the loaded surface so the leg
  // gets a real smile rather than a synthetic one.
  function toDeribitExpiry(v) {
    if (!v) return null;
    const s = String(v).trim();
    if (/^\d{1,2}[A-Za-z]{3}\d{2}$/.test(s)) return s.toUpperCase();
    const m = s.match(/^(\d{4})-(\d{2})-(\d{2})/);
    if (!m) return null;
    const y = +m[1], mo = +m[2], d = +m[3];

    const smiles = (typeof volSurface !== "undefined" && volSurface && volSurface.smiles) || [];
    for (const sm of smiles) {
      const c = (sm.expiry_code || "").match(/^(\d{1,2})([A-Z]{3})(\d{2})$/);
      if (c && +c[1] === d && MON.indexOf(c[2]) === mo - 1 && 2000 + +c[3] === y) {
        return sm.expiry_code;            // exact surface match
      }
    }
    // Deribit writes single-digit days without a leading zero (5DEC26).
    return `${d}${MON[mo - 1]}${String(y).slice(2)}`;
  }

  // B3: price it ourselves first. Load the option legs into the Pricing page
  // (perp legs are A4 direction-only and have no vol to price) and jump there.
  function priceIt(p) {
    const all = (p.proposal || {}).legs || [];
    const opts = all.filter((l) => (l.kind || "option") === "option");
    if (!opts.length) { alert("This proposal has no option legs to price."); return; }
    if (typeof legs === "undefined" || typeof addLeg !== "function") {
      alert("Pricing page isn't loaded yet — open Pricing once, then try again.");
      return;
    }
    legs.length = 0;
    opts.forEach((l) => {
      // Pricing takes direction from `side` and treats quantity as a magnitude
      // (app.js: dir = side === "buy" ? 1 : -1). The v4 trade carries the sign
      // in BOTH side and qty, so passing qty through would cancel the side out
      // and silently flip a sell into a buy.
      const q = Number(l.qty);
      const side = l.side ? String(l.side).toLowerCase() : (q < 0 ? "sell" : "buy");
      addLeg(side, String(l.opt || "C").toUpperCase(), l.strike, "0",
        Math.abs(q) || 1, toDeribitExpiry(l.expiry), l.counterparty || "");
    });
    // Point the global expiry selector at the legs' expiry too, so "Compute"
    // and the chain loader operate on the same maturity the proposal used.
    const es = document.getElementById("expiry-select");
    const code = toDeribitExpiry((opts.find((l) => l.expiry) || {}).expiry);
    if (es && code) {
      for (let i = 0; i < es.options.length; i++) {
        if (es.options[i].value === code) { es.value = code; break; }
      }
    }
    const cp = document.getElementById("cpty-pricing-select");
    const first = (opts.find((l) => l.counterparty) || {}).counterparty;
    if (cp && first) {
      for (let i = 0; i < cp.options.length; i++) {
        if (cp.options[i].value === first) { cp.value = first; break; }
      }
    }
    const nav = document.querySelector('.nav-item[data-page="pricing"]');
    if (nav) nav.click();
    const skipped = all.length - opts.length;
    console.log("agents → pricing: " + opts.length + " option leg(s) from proposal #" + p.id +
      (skipped ? "; " + skipped + " perp leg(s) skipped (A4)" : ""));
  }

  // Replay a proposal on the v4 page the way Lucas does it by hand: pick the
  // asset, Load Risk Profile, set the run's parameters, Run Optimizer. Then
  // lay the agent's own legs on top as what-if legs so both can be compared on
  // the same chart: an optimizer proposal shows the fresh run ticked and the
  // agent's legs off; a row/manual proposal shows the agent's legs on and the
  // optimizer's suggestions unticked.
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function v4Set(id, v) {
    const el = document.getElementById(id);
    if (!el || v == null) return;
    el.value = String(v);
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function v4Check(id, on) {
    const el = document.getElementById(id);
    if (!el || on == null || el.checked === !!on) return;
    el.checked = !!on;
    el.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function v4Status(html) {
    const el = document.getElementById("optv4-pricing-back-status");
    if (!el) return;
    el.innerHTML = html;
    el.style.display = "";
  }

  // An agent leg -> a v4 what-if leg (same shape optv4AddManualLeg builds).
  function v4ManualLeg(l, S0, on) {
    const code = toDeribitExpiry(l.expiry);
    const m = String(l.expiry || "").match(/^(\d{4})-(\d{2})-(\d{2})/);
    let expDate = m ? new Date(Date.UTC(+m[1], +m[2] - 1, +m[3], 8)) : null;
    if (!expDate && code) {
      const c = code.match(/^(\d{1,2})([A-Z]{3})(\d{2})$/);
      if (c) expDate = new Date(Date.UTC(2000 + +c[3], MON.indexOf(c[2]), +c[1], 8));
    }
    if (!expDate) return null;
    const dte = Math.max((expDate - Date.now()) / 86400000, 0);
    const K = Number(l.strike), qAbs = Math.abs(Number(l.qty));
    if (!(K > 0) || !(qAbs > 0)) return null;
    const side = String(l.side || (Number(l.qty) < 0 ? "Sell" : "Buy")).toLowerCase() === "sell" ? "Sell" : "Buy";
    const opt = String(l.opt || "C").toUpperCase();
    const iv = optv4IvForExpiry(code);
    const T = dte / 365.25;
    const price = T > 0 ? bsPrice(S0, K, T, 0, iv / 100, opt)
      : (opt === "C" ? Math.max(S0 - K, 0) : Math.max(K - S0, 0));
    return { _mid: ++optv4LegSeq, _on: on, side, opt, strike: K,
             qty: side === "Buy" ? qAbs : -qAbs, dte, iv_pct: iv, expiry_code: code,
             bs_price_usd: price };
  }

  async function validateInV4(p) {
    if (typeof optv4Load !== "function") { alert("The v4 page isn't loaded."); return; }
    let d;
    try { d = await api("/api/agents/proposals/" + p.id + "/v4"); }
    catch (e) { alert("Could not load proposal #" + p.id + ": " + e.message); return; }
    const P = d.params || {};
    // Roll-sweep runs are optimizer runs too: keep v4's own trades ticked. Only
    // the like-for-like baseline is a designed trade (no v4 run to match).
    const fromOptimizer = d.agent === "optimizer" ||
      (d.agent === "roll_sweep" && !/baseline/i.test(String(d.kind || "")));
    const notes = [];

    // 1. Asset, then the page, then its own first step: Load Risk Profile.
    if (currentAsset !== d.asset) {
      const ab = document.querySelector('.asset-btn[data-asset="' + d.asset + '"]');
      if (ab) ab.click();
    }
    const nav = document.querySelector('.nav-item[data-page="optv4"]');
    if (nav) nav.click();
    v4Status("Agents proposal #" + d.id + " (" + esc(d.asset) + "): loading the risk profile…");
    try { await optv4Load(); } catch (e) { v4Status("Load Risk Profile failed: " + esc(e.message)); return; }
    if (!optv4Data) { v4Status("Load Risk Profile returned no book."); return; }

    // 2. The run's settings, field by field as the page posts them.
    optv4ManualTarget = null;
    // Load the exact target profile the agent fitted, then wait for v4 to fetch it.
    const tf = P.target_profile_file || "";
    const ts = document.getElementById("optv4-target-select");
    if (ts && tf && ![...ts.options].some((o) => o.value === tf)) {
      ts.add(new Option(tf.replace(/\.csv$/i, "") + " (from agents)", tf));
    }
    v4Set("optv4-target-select", tf);
    optv4TargetProfileFile = tf;
    if (typeof optv4SyncTargetControls === "function") optv4SyncTargetControls();
    try { if (typeof optv4FetchTargetProfile === "function") await optv4FetchTargetProfile(); }
    catch (e) { notes.push("target profile " + tf + " did not load: " + e.message); }
    v4Set("optv4-target-trough-payoff", P.parametric_trough_payoff);
    v4Check("optv4-target-asymmetric-toggle", true);
    if (P.parametric_low_floor_ratio != null) v4Set("optv4-target-down-pct", +(P.parametric_low_floor_ratio * 100).toFixed(2));
    if (P.parametric_high_plateau_ratio != null) v4Set("optv4-target-up-pct", +(P.parametric_high_plateau_ratio * 100).toFixed(2));
    if (typeof optv4UpdateTargetShapeReadouts === "function") optv4UpdateTargetShapeReadouts();

    const te = document.getElementById("optv4-target-expiry");
    if (te && P.target_expiry) {
      if (![...te.options].some((o) => o.value === P.target_expiry)) {
        te.add(new Option(P.target_expiry + " (from agents)", P.target_expiry));
        notes.push(P.target_expiry + " is not on today's vol surface; added it to the list");
      }
      v4Set("optv4-target-expiry", P.target_expiry);
    }
    const cs = document.getElementById("optv4-counterparties");
    if (cs) {
      const want = (P.counterparties || []).map((c) => String(c).toLowerCase());
      [...cs.options].forEach((o) => { o.selected = want.length ? want.includes(o.value.toLowerCase()) : false; });
      cs.dispatchEvent(new Event("change", { bubbles: true }));
    }
    const nums = {
      "optv4-lam-factor": P.lam_factor, "optv4-downside-factor": P.downside_factor,
      "optv4-t90-weight": P.t90_weight, "optv4-atm-concentration": P.atm_concentration,
      "optv4-mu-factor": P.mu_factor, "optv4-cash-neutrality-factor": P.cash_neutrality_factor,
      "optv4-unwind-discount": P.unwind_discount, "optv4-new-position-penalty": P.new_position_penalty,
      "optv4-roll-dte-threshold": P.roll_dte_threshold, "optv4-collateral-budget-pct": P.collateral_budget_pct,
      "optv4-max-qty": P.max_qty, "optv4-max-trades": P.max_trades, "optv4-delta-band": P.delta_band_usd,
      "optv4-custom-spot": "",
      // Ported from v2: the agents don't set these, so replay with them off.
      "optv4-carry-lean": P.carry_lean != null ? 100 * P.carry_lean : 0,
      "optv4-carry-horizon-days": P.carry_horizon_days ?? 30,
      "optv4-max-carry": P.max_carry_usd ?? "",
      "optv4-deribit-margin": P.deribit_margin_usd ?? "",
      "optv4-survive-drop": P.survive_drop_pct ?? "",
      "optv4-co-move-beta": P.co_move_beta ?? 0,
      "optv4-anchor-pillar": P.anchor_pillar || "t90",
    };
    Object.keys(nums).forEach((id) => v4Set(id, nums[id]));
    v4Check("optv4-roll-itm-only", P.roll_itm_only);
    v4Check("optv4-enable-box-neutralizer", P.enable_box_neutralizer);
    v4Check("optv4-enable-composite-unwind", P.enable_composite_unwind);
    v4Check("optv4-enable-delta-rehedge", P.enable_delta_rehedge);
    // The server defaults allow_perps to true; the page defaults it off for FIL.
    v4Check("optv4-allow-perps", P.allow_perps ?? true);
    v4Check("optv4-pillar-anchor", !!P.pillar_anchor);
    v4Check("optv4-roll-use-ticked", false);
    v4Check("optv4-exclude-collar-loans", true);
    if (typeof P.bid_ask_vol_pts === "number") {
      document.querySelectorAll("#optv4-volpts-list .opt-volpts-input").forEach((i) => { i.value = P.bid_ask_vol_pts; });
    }
    // The agents run on the whole book with no forced rolls; say so if the page
    // would scope it differently.
    if (tmSelected && tmSelected.size) notes.push(tmSelected.size + " Trade Management selection(s) will be sent as forced rolls - clear them for an exact replay");
    if (optv2BaseIds()) notes.push("a Deals scope is active, so the run covers only part of the book");

    // A roll-sweep proposal closed exactly its chosen legs (engine manual
    // roll mode): replay it with v4's "use ticked rows" and those legs ticked.
    const rollIds = Number(P.roll_dte_threshold) === -1 && Array.isArray(P.forced_roll_ids)
      ? P.forced_roll_ids.map(Number) : [];
    if (rollIds.length && typeof optv4RenderRollCandidates === "function") {
      v4Set("optv4-roll-dte-threshold", 3650);              // list every leg; the ticks decide
      document.querySelectorAll("#optv4-dte-list .optv4-dte-input").forEach((i) => { i.value = 3650; });
      v4Check("optv4-roll-use-ticked", true);
      optv4RenderRollCandidates();                          // settles the candidate set
      optv4RollSel = new Set(rollIds);
      optv4RenderRollCandidates();
      notes.push("roll replay: " + rollIds.length + " leg(s) ticked to roll ('use ticked rows')");
    }

    // 3. Run Optimizer and wait for the result (the page's own handler).
    optv4SyncRunEnabled();
    const runBtn = document.getElementById("btn-run-optv4");
    if (!runBtn || runBtn.disabled) { v4Status("Run Optimizer is disabled - check the target expiry."); return; }
    v4Status("Agents proposal #" + d.id + ": running the optimizer with the agent's settings…");
    optv4OptResult = null;
    optv4HideError();                       // an old error must not end the wait
    runBtn.click();
    const errBox = document.getElementById("optv4-error");
    const t0 = Date.now();
    while (!optv4OptResult && !(errBox && errBox.offsetParent) && Date.now() - t0 < 15 * 60 * 1000) await sleep(500);
    if (!optv4OptResult) { v4Status("The run did not finish - see the error above."); return; }

    // 4. The agent's legs as what-if legs on the same chart.
    const S0 = optv4Data.eth_spot || 0;
    const legsIn = d.legs || [];
    const optLegs = legsIn.filter((l) => (l.kind || "option") === "option" && !/BOX/i.test(String(l.strategy || "")));
    const perps = legsIn.filter((l) => l.kind === "perp" || String(l.opt).toUpperCase() === "F");
    optv4ManualLegs = optv4ManualLegs.filter((l) => !l._agents);
    optLegs.forEach((l) => {
      const m = v4ManualLeg(l, S0, !fromOptimizer);
      if (m) { m._agents = d.id; optv4ManualLegs.push(m); }
    });
    if (!fromOptimizer && optLegs.length) {
      optv4ReplDeselected = new Set((optv4Replacements || []).map((t) => t._idx));
      document.querySelectorAll(".optv4-repl-cb").forEach((cb) => { cb.checked = false; });
      const all = document.getElementById("optv4-repl-all");
      if (all) all.checked = false;
    }
    optv4RenderManualLegs();
    optv4RefreshAfterWhatIf();
    if (perps.length) notes.push(perps.length + " perp leg(s) are not plotted: what-if legs are options only (A4: perps change direction, not shape)");

    v4Status("<b>Agents proposal #" + d.id + "</b> (" + esc(d.asset) + ", " + esc(d.kind) + ", routed " +
      esc(String(d.route).toUpperCase()) + ") replayed: risk profile loaded, settings " +
      (d.params_source === "stored" ? "as the agent ran them" : d.params_source === "summary"
        ? "read from the proposal summary" : "from today's policy preset") +
      ". <b>Target: " + esc(tf ? tf.replace(/\.csv$/i, "") : "parametric V " + P.parametric_trough_payoff / 1e6 + "M") + "</b>" +
      " (λ " + P.lam_factor + ", κ " + P.downside_factor + ", T+90 " + P.t90_weight + ", max " + P.max_trades +
      " trades, " + esc(P.target_expiry || "") + ").<br>" +
      (fromOptimizer
        ? "The trade table is today's fresh run. The agent's " + optLegs.length +
          " leg(s) are in What-if legs, switched off - tick them to compare with what it proposed."
        : "The agent's " + optLegs.length + " designed leg(s) are on as What-if legs; the optimizer's own " +
          "suggestions are unticked for comparison.") +
      (notes.length ? '<br><span style="color:#f59e0b">' + notes.map(esc).join("; ") + "</span>" : ""));
  }

  document.addEventListener("click", async (ev) => {
    if (!(ev.target instanceof HTMLElement)) return;
    const gt = ev.target.closest("[data-gtab]");
    if (gt) { GTAB = gt.dataset.gtab; renderGateLog(); return; }
    const pf = ev.target.closest("[data-pfilter]");
    if (pf) { PFILTER = pf.dataset.pfilter; renderProposals(); return; }
    if (ev.target.closest("[data-pall]")) { PALL = !PALL; renderProposals(); return; }
    const st = ev.target.closest("[data-star]");
    if (st) {
      const p = PROPS.find((x) => String(x.id) === st.dataset.star);
      if (!p) return;
      const on = !p.starred;
      try {
        await api("/api/agents/proposals/" + p.id + "/star", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ starred: on }),
        });
        p.starred = on ? 1 : 0;
      } catch (e) { alert("Could not " + (on ? "star" : "unstar") + " #" + p.id + ": " + e.message); }
      renderProposals();
      return;
    }
    const fold = ev.target.closest("[data-fold]");
    if (fold) { toggleFold(fold.closest("section")); return; }
    const t = ev.target.closest("[data-show],[data-run],[data-price],[data-v4],[data-decide],button");
    if (!t) return;

    if (t.dataset.run) {
      ev.stopPropagation();
      const n = t.dataset.run;
      t.textContent = "…"; t.disabled = true;
      try {
        const r = await api("/api/agents/run/" + n, {
          method: "POST", headers: { "Content-Type": "application/json" },
          // The optimizer sweeps the asset on screen (it defaulted to ETH).
          body: JSON.stringify({ deliver: false, use_ai: true,
                                 ctx: n === "optimizer" ? { assets: [asset()] } : null }),
        });
        selected = n;
        $("agents-output-name").textContent = "— " + n;
        setOutput(r.text);
      } catch (e) { $("agents-output").textContent = "Failed: " + e.message; }
      t.textContent = "Run"; t.disabled = false; load();
      return;
    }
    if (t.dataset.price) {
      const p = PROPS.find((x) => String(x.id) === t.dataset.price);
      if (p) priceIt(p);
      return;
    }
    if (t.dataset.v4) {
      const p = PROPS.find((x) => String(x.id) === t.dataset.v4);
      if (p) validateInV4(p);
      return;
    }
    if (t.dataset.decide) {
      await api("/api/agents/proposals/" + t.dataset.decide, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status: t.dataset.status, by: "desk" }),
      });
      load();
      return;
    }
    if (t.dataset.show) { show(t.dataset.show); return; }

    if (t.id === "btn-agents-roll-find") {
      ROLL.dte = Math.max(0, parseInt($("agents-roll-dte").value, 10) || 0);
      ROLL.msg = "Loading...";
      renderRoll();
      try {
        ROLL.data = await api("/api/agents/roll-candidates/" + asset() + "?dte=" + ROLL.dte);
        ROLL.sel = new Set(ROLL.data.legs.map((l) => l.id));
        ROLL.into = "";                                    // the default follows the ticked legs
        ROLL.msg = "";
      } catch (e) { ROLL.msg = "Could not load: " + e.message; }
      renderRoll();
      return;
    }
    if (t.dataset.rollexp) {
      const legs = rollLegs().filter((l) => l.expiry === t.dataset.rollexp);
      const allOn = legs.every((l) => ROLL.sel.has(l.id));
      legs.forEach((l) => { if (allOn) ROLL.sel.delete(l.id); else ROLL.sel.add(l.id); });
      renderRoll();
      return;
    }
    if (t.id === "btn-agents-roll-run") {
      const picked = rollLegs().filter((l) => ROLL.sel.has(l.id));
      if (!picked.length) return;
      ROLL.busy = true; ROLL.msg = "";
      renderRoll();
      try {
        const r = await api("/api/agents/run/roll-sweep", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ deliver: false, use_ai: false, ctx: { assets: [asset()], roll: {
            ids: picked.map((l) => l.id), into: ROLL.into || ROLL.auto || (ROLL.data && ROLL.data.into),
            dte: ROLL.dte, expiries: [...new Set(picked.map((l) => l.expiry))] } } }),
        });
        ROLL.busy = false;
        ROLL.msg = "Done - the roll proposals are on Proposals (ROLL).";
        await load();
        $("agents-output-name").textContent = "- roll sweep";
        setOutput(r.text);
      } catch (e) { ROLL.busy = false; ROLL.msg = "Failed: " + e.message; renderRoll(); }
      return;
    }
    if (t.id === "btn-agents-cpty-all") {
      document.querySelectorAll(".ag-cpty").forEach((c) => { c.checked = true; });
      return;
    }
    if (t.id === "btn-agents-cpty-save") {
      const picked = [...document.querySelectorAll(".ag-cpty")].filter((c) => c.checked).map((c) => c.value);
      if (!picked.length) { renderCptys("Tick at least one."); return; }
      try {
        CPTY = await api("/api/agents/counterparties/" + asset(), {
          method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ counterparties: picked, by: "desk" }),
        });
        renderCptys("Saved - the next sweep uses " + (CPTY.selected.length ? CPTY.selected.join(", ") : "all") + ".");
      } catch (e) { renderCptys("Not saved: " + e.message); }
      return;
    }
    if (t.id === "btn-agents-refresh") load();
    if (t.id === "btn-agents-doc") {
      const box = $("agents-doc");
      const openNow = box.style.display === "none";
      box.style.display = openNow ? "" : "none";
      t.textContent = openNow ? "Hide the manual" : "Read the manual";
      if (openNow && DOC == null) {
        $("agents-doc-body").textContent = "Loading…";
        try {
          const r = await fetch("/static/strategy.md");
          DOC = r.ok ? mdToHtml(await r.text())
                     : "<p>Strategy document not found on the server.</p>";
        } catch (e) { DOC = "<p>Could not load the strategy document: " + esc(e.message) + "</p>"; }
        $("agents-doc-body").innerHTML = DOC;
      }
    }
    if (t.id === "btn-agents-kill") {
      const on = $("agents-kill-state").textContent.indexOf("KILL") === 0;
      await api("/api/agents/flags", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key: "kill_switch", value: on ? "off" : "on", by: "desk" }),
      });
      load();
    }
    if (t.id === "btn-agents-policy-reload") { load(); return; }
    if (t.id === "btn-agents-policy-save") {
      try {
        // Start from the raw JSON so the optimizer preset survives, then let
        // the form fields win for everything they cover.
        let base;
        try { base = JSON.parse($("agents-policy-json").value); }
        catch (e) { base = { ...POLICY }; }
        const body = readPolicyForm(base);
        body.is_example = false;
        await api("/api/agents/policy/" + asset(), {
          method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        $("agents-policy-msg").textContent = "Saved.";
        load();
      } catch (e) { $("agents-policy-msg").textContent = "Not saved: " + e.message; }
    }
  });

  const navItem = document.querySelector('.nav-item[data-page="agents"]');
  if (navItem) navItem.addEventListener("click", load);
  // Switching ETH / FIL while the page is open reloads it for that asset.
  document.querySelectorAll(".asset-btn").forEach((b) => b.addEventListener("click", () => {
    if ($("agents-props") && $("agents-props").offsetParent !== null) load();
  }));
})();
