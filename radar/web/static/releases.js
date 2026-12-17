// The Releases page: a timeline per release, managers as rings on it.
//
// Everything is computed on the server (radar/releases.py); this file only
// draws it. Every manager's ring hangs from the Today line — a release is one
// calendar for everybody — and moves along with it. Its arc is how much of
// their people's tickets are done (weighted by stage); its colour is the risk, green to red as
// the freezes approach with work still to do or in progress. Click a manager to
// fan out their people; click a person (or a QA owner) for their tickets.
(function () {
  "use strict";
  const SVG = "http://www.w3.org/2000/svg";
  const STAGES = ["todo", "dev", "verify", "done"];
  const STAGE_LABEL = { todo: "To do", dev: "In progress", verify: "With QA", done: "Done" };
  const W = 1200, GUTTER = 250, X0 = 280, X1 = 1150;
  const AXIS_Y = 64, LANE_TOP = 118, LANE_H = 96, DEV_H = 60;

  const app = document.getElementById("rel-app");
  const tip = document.getElementById("rel-tip");
  let data = JSON.parse(document.getElementById("rel-data").textContent || "{}");
  const state = {
    release: null,
    open: new Set(),        // expanded managers, by name
    focus: null,            // {kind: "manager"|"dev"|"qa", manager, name}
    ticket: null,           // a ticket key a link pointed at: its card is highlighted
    milestone: null,        // a milestone key a link pointed at
  };
  // Deep links: /releases?release=2027.1.0&manager=<name>&person=<name>&ticket=HUB-1&milestone=code_freeze
  const linked = new URLSearchParams(location.search);
  let pendingLink = ["release", "manager", "person", "ticket", "milestone"].some((k) => linked.get(k));
  let scrollToTicket = false;

  function applyLink(rels) {
    pendingLink = false;
    const same = (a, b) => (a || "").toLocaleLowerCase() === (b || "").toLocaleLowerCase();
    const ri = rels.findIndex((r) => r.name === linked.get("release"));
    state.release = ri >= 0 ? ri : Math.max(0, rels.findIndex((r) => r.current));
    const rel = rels[state.release];
    if (!rel) return;
    const mName = linked.get("manager"), person = linked.get("person"), key = linked.get("ticket");
    state.milestone = linked.get("milestone") || null;
    const m = mName && rel.managers.find((m) => same(m.name, mName));
    if (m) { state.open.add(m.name); state.focus = { kind: "manager", manager: m.name, name: m.name }; }
    const pick = (test) => {
      for (const mm of (m ? [m] : rel.managers)) {
        const d = mm.devs.find(test);
        if (d) { state.open.add(mm.name); state.focus = { kind: "dev", manager: mm.name, name: d.name }; return true; }
      }
      return false;
    };
    if (person) pick((d) => same(d.name, person));
    if (key) {
      state.ticket = key.toUpperCase();
      scrollToTicket = true;
      const inFocus = state.focus && state.focus.kind === "dev";
      if (!inFocus && !pick((d) => d.tickets.some((t) => t.key === state.ticket))) {
        const q = rel.qa.find((q) => q.tickets.some((t) => t.key === state.ticket));
        if (q) state.focus = { kind: "qa", name: q.name };
      }
    }
  }

  // keep the address bar a link to what is on screen, so it can be copied and shared
  function syncLink(rel) {
    const q = new URLSearchParams();
    q.set("release", rel.name);
    const f = state.focus;
    if (f && f.kind !== "qa") q.set("manager", f.manager);
    if (f && f.kind === "dev") q.set("person", f.name);
    if (state.ticket) q.set("ticket", state.ticket);
    if (state.milestone) q.set("milestone", state.milestone);
    const url = location.pathname + "?" + q.toString();
    if (url !== location.pathname + location.search) history.replaceState(null, "", url);
  }

  // ---------------------------------------------------------------- helpers
  function el(tag, attrs, ...kids) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") n.className = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat()) {
      if (kid === null || kid === undefined || kid === false) continue;
      n.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return n;
  }
  function s(tag, attrs, ...kids) {
    const n = document.createElementNS(SVG, tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v);
    }
    for (const kid of kids.flat()) {
      if (kid === null || kid === undefined || kid === false) continue;
      n.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return n;
  }
  const x = (pos) => X0 + Math.max(0, Math.min(1, pos)) * (X1 - X0);
  const pct = (v) => Math.round(v * 100) + "%";
  // the risk colour, as releases.risk_colour draws it: green 0 → red 1
  const riskHsl = (r) => `hsl(${Math.round(135 * (1 - Math.max(0, Math.min(1, r))))}, 72%, 50%)`;
  function fmtDate(iso, withYear) {
    if (!iso) return "not set";
    const d = new Date(iso + "T12:00:00");
    return d.toLocaleDateString(undefined, withYear
      ? { month: "short", day: "numeric", year: "numeric" } : { month: "short", day: "numeric" });
  }
  function riskWord(r) {
    return r < 0.25 ? "on track" : r < 0.5 ? "watch" : r < 0.75 ? "at risk" : "critical";
  }
  function arc(cx, cy, r, from, to) {
    // An SVG path for the arc from `from` to `to` (fractions of a turn, 0 = top).
    if (to - from >= 0.9999) to = from + 0.9999;
    const a0 = 2 * Math.PI * from - Math.PI / 2, a1 = 2 * Math.PI * to - Math.PI / 2;
    const large = to - from > 0.5 ? 1 : 0;
    return `M ${cx + r * Math.cos(a0)} ${cy + r * Math.sin(a0)} ` +
           `A ${r} ${r} 0 ${large} 1 ${cx + r * Math.cos(a1)} ${cy + r * Math.sin(a1)}`;
  }

  function showTip(evt, lines) {
    tip.replaceChildren(...lines.filter(Boolean).map((l, i) =>
      el("div", { class: i === 0 ? "rel-tip-title" : "" }, l)));
    tip.hidden = false;
    const pad = 14;
    let left = evt.clientX + pad, top = evt.clientY + pad;
    const r = tip.getBoundingClientRect();
    if (left + r.width > window.innerWidth - 8) left = evt.clientX - r.width - pad;
    if (top + r.height > window.innerHeight - 8) top = evt.clientY - r.height - pad;
    tip.style.left = left + "px";
    tip.style.top = top + "px";
  }
  const hideTip = () => { tip.hidden = true; };
  function tipFor(g) {
    const st = g.stats || {};
    return [
      g.name,
      `${g.total} ticket${g.total === 1 ? "" : "s"} · ${pct(g.completion)} progress · ${riskWord(g.risk)}`,
      `${st.todo || 0} to do · ${st.dev || 0} in progress · ${st.verify || 0} with QA · ${st.done || 0} done`,
      g.stuck ? `${g.stuck} not moved for 10+ days` : null,
      g.no_mr ? `${g.no_mr} in progress with no merge request` : null,
      g.reasons && g.reasons.length && g.risk >= 0.25 ? "Risk: " + g.reasons.join(", ") : null,
    ];
  }

  // ------------------------------------------------------------------ rings
  function ring(cx, cy, r, g, opts) {
    const w = opts.width || 6;
    const live = !opts.static;   // the legend's examples are pictures, not controls
    const grp = s("g", { class: "rel-ring" + (opts.cls ? " " + opts.cls : ""),
                         tabindex: live ? 0 : null, role: live ? "button" : null,
                         "aria-label": live ? `${g.name}: ${pct(g.completion)} progress, ${riskWord(g.risk)}` +
                           (g.reasons && g.reasons.length && g.risk >= 0.25 ? `; risk: ${g.reasons.join(", ")}` : "") : null });
    if (g.total && g.risk >= 0.5) {
      grp.append(s("circle", { cx, cy, r: r + w, fill: g.colour, opacity: 0.12 + 0.18 * g.risk,
                               class: "rel-halo" }));
    }
    grp.append(s("circle", { cx, cy, r, class: "rel-ring-bg", "stroke-width": w }));
    // the thin inner ring: how the tickets split across the four stages
    let at = 0;
    for (const st of STAGES) {
      const n = (g.stats || {})[st] || 0;
      if (!g.total || !n) continue;
      const f = n / g.total;
      grp.append(s("path", { d: arc(cx, cy, r - w - 1.5, at, at + f), class: "rel-seg rel-seg-" + st,
                             "stroke-width": 2.2 }));
      at += f;
    }
    if (g.total) {
      grp.append(s("path", { d: arc(cx, cy, r, 0, Math.max(0.004, g.completion)), stroke: g.colour,
                             "stroke-width": w, class: "rel-arc" }));
    }
    grp.append(s("circle", { cx, cy, r: r - w - 3.5, class: "rel-ring-face" }));
    grp.append(s("text", { x: cx, y: cy + (opts.small ? 3.5 : 4.5), class: "rel-initials" + (opts.small ? " small" : "") },
                 g.initials));
    grp.addEventListener("mousemove", (e) => showTip(e, tipFor(g)));
    grp.addEventListener("mouseleave", hideTip);
    if (live) {
      grp.addEventListener("focus", () => {
        const b = grp.getBoundingClientRect();
        showTip({ clientX: b.right, clientY: b.top }, tipFor(g));
      });
      grp.addEventListener("blur", hideTip);
    }
    if (opts.onclick) {
      grp.addEventListener("click", opts.onclick);
      grp.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); opts.onclick(e); } });
    }
    return grp;
  }

  const PRD_WORD = { signed: "PRD signed off", uploaded: "PRD uploaded, not signed off", missing: "no PRD" };

  function prdLine(c) {
    // "PRD 3 signed · 1 awaiting sign-off · 2 missing", coloured; null without epics
    if (!c || !(c.signed + c.uploaded + c.missing)) return null;
    const parts = [];
    if (c.signed) parts.push(["signed", `${c.signed} signed`]);
    if (c.uploaded) parts.push(["uploaded", `${c.uploaded} awaiting sign-off`]);
    if (c.missing) parts.push(["missing", `${c.missing} missing`]);
    return parts;
  }

  function prdBeads(cx, cy, r, epics, side) {
    // one bead per epic on an arc above the ring, clear of the spoke and the name
    const g = s("g", { class: "rel-prd-beads" });
    const shown = epics.slice(0, 7);
    const step = 22, start = -90 - ((shown.length - 1) * step) / 2;
    shown.forEach((e, i) => {
      const a = (start + i * step) * Math.PI / 180;
      const bx = cx + r * Math.cos(a), by = cy + r * Math.sin(a);
      const b = s("circle", { cx: bx, cy: by, r: 3.6, class: "rel-prd rel-prd-" + e.prd });
      b.addEventListener("mousemove", (ev) => {
        ev.stopPropagation();
        showTip(ev, [`${e.key} · ${e.summary}`, `${PRD_WORD[e.prd]} · epic is ${e.status}`,
                     ...e.files.map((f) => "📄 " + f)]);
      });
      b.addEventListener("mouseleave", hideTip);
      if (e.url) b.addEventListener("click", (ev) => { ev.stopPropagation(); window.open(e.url, "_blank", "noopener"); });
      g.append(b);
    });
    if (epics.length > shown.length) {
      g.append(s("text", { x: cx + (side > 0 ? r + 4 : -r - 4), y: cy - r + 3, class: "rel-prd-more" + (side > 0 ? "" : " end") },
                 "+" + (epics.length - shown.length)));
    }
    return g;
  }

  function stageBar(stats, total, width) {
    const bar = el("span", { class: "rel-bar", style: `width:${width}px` });
    for (const st of STAGES) {
      const n = stats[st] || 0;
      if (!n) continue;
      bar.append(el("span", { class: "rel-bar-" + st, style: `flex:${n}`, title: `${STAGE_LABEL[st]}: ${n}` }));
    }
    if (!total) bar.append(el("span", { class: "rel-bar-empty", style: "flex:1" }));
    return bar;
  }

  // --------------------------------------------------------------- timeline
  function axis(svg, rel, height) {
    const ms = rel.milestones.filter((m) => m.pos !== null);
    for (let i = 0; i < ms.length - 1; i++) {
      svg.append(s("rect", { x: x(ms[i].pos), y: AXIS_Y - 22, width: Math.max(0, x(ms[i + 1].pos) - x(ms[i].pos)),
                             height: height - AXIS_Y + 10, class: "rel-phase" + (i % 2 ? " alt" : "") }));
    }
    const ko = rel.milestones.find((m) => m.key === "kick_off");
    const rl = rel.milestones.find((m) => m.key === "release");
    if (ko && ko.date && rl && rl.date) {
      const d0 = new Date(ko.date + "T12:00:00"), d1 = new Date(rl.date + "T12:00:00");
      const span = (d1 - d0) / 864e5;
      for (let d = 7; d < span; d += 7) {
        svg.append(s("line", { x1: x(d / span), x2: x(d / span), y1: AXIS_Y - 4, y2: AXIS_Y + 4, class: "rel-week" }));
      }
    }
    svg.append(s("line", { x1: X0, x2: X1, y1: AXIS_Y, y2: AXIS_Y, class: "rel-axis-bg" }));
    if (rel.today_pos !== null) {
      svg.append(s("line", { x1: X0, x2: x(rel.today_pos), y1: AXIS_Y, y2: AXIS_Y, class: "rel-axis-done",
                             stroke: "url(#rel-axis)" }));
    }
    svg.append(s("path", { d: `M ${X1 + 4} ${AXIS_Y - 7} L ${X1 + 16} ${AXIS_Y} L ${X1 + 4} ${AXIS_Y + 7}`,
                           class: "rel-arrow" }));
    for (const m of ms) {
      const mx = x(m.pos);
      svg.append(s("line", { x1: mx, x2: mx, y1: AXIS_Y + 12, y2: height - 12, class: "rel-guide" }));
      const g = s("g", { class: "rel-ms" + (m.passed ? " passed" : "") + (m.key === state.milestone ? " linked" : "") });
      g.append(s("line", { x1: mx, x2: mx, y1: AXIS_Y - 12, y2: AXIS_Y + 12, class: "rel-ms-tick" }));
      g.append(s("text", { x: mx, y: AXIS_Y - 20, class: "rel-ms-short" }, m.short));
      g.append(s("text", { x: mx, y: AXIS_Y + 28, class: "rel-ms-date" }, fmtDate(m.date)));
      g.addEventListener("mousemove", (e) => showTip(e, [m.label, fmtDate(m.date, true), m.passed ? "passed" : null]));
      g.addEventListener("mouseleave", hideTip);
      svg.append(g);
    }
    // milestones with no date yet: named at the end of the line, so their absence shows
    const unset = rel.milestones.filter((m) => m.pos === null);
    if (unset.length) {
      svg.append(s("text", { x: X1, y: AXIS_Y - 40, class: "rel-ms-unset" },
                   unset.map((m) => m.short).join(" · ") + " — dates not set"));
    }
  }

  function timeline(rel) {
    const managers = rel.managers;
    // Everyone is on the same calendar: every manager's ring hangs under Today.
    const tp = rel.today_pos === null ? 0 : Math.max(0, Math.min(1, rel.today_pos));
    const tx = x(tp);
    const fanRight = tx < X1 - 380;
    let height = LANE_TOP;
    const lanes = managers.map((m) => {
      const open = state.open.has(m.name);
      const h = open ? Math.max(LANE_H, m.devs.length * DEV_H + 28) : LANE_H;
      const lane = { m, top: height, h, open };
      height += h;
      return lane;
    });
    height = Math.max(height + 24, LANE_TOP + 40);
    const svg = s("svg", { viewBox: `0 0 ${W} ${height}`, class: "rel-svg", role: "img",
                           "aria-label": `Timeline of ${rel.name}` });
    svg.append(s("defs", {},
      s("linearGradient", { id: "rel-axis", x1: 0, x2: 1 },
        s("stop", { offset: "0%", "stop-color": "#3b82f6", "stop-opacity": 0.9 }),
        s("stop", { offset: "100%", "stop-color": "#22c55e", "stop-opacity": 0.9 }))));
    lanes.forEach((ln, i) => {
      svg.append(s("rect", { x: 0, y: ln.top, width: W, height: ln.h,
                             class: "rel-lane" + (i % 2 ? " alt" : "") + (ln.open ? " open" : "") }));
    });
    axis(svg, rel, height);

    // today, and the managers hanging from it
    svg.append(s("line", { x1: tx, x2: tx, y1: AXIS_Y - 8, y2: height - 8, class: "rel-today" }));
    const label = "Today · " + fmtDate(rel.today);
    const lw = label.length * 6.4 + 16;
    svg.append(s("rect", { x: tx - lw / 2, y: AXIS_Y + 36, width: lw, height: 18, rx: 9, class: "rel-today-pill" }));
    svg.append(s("text", { x: tx, y: AXIS_Y + 49, class: "rel-today-text" }, label));

    lanes.forEach((ln) => {
      const m = ln.m, cy = ln.top + ln.h / 2;
      const toggle = () => {
        if (state.open.has(m.name)) state.open.delete(m.name); else state.open.add(m.name);
        state.focus = { kind: "manager", manager: m.name, name: m.name };
        render();
      };
      const fo = s("foreignObject", { x: 12, y: cy - (LANE_H - 8) / 2, width: GUTTER - 20, height: LANE_H - 8 });
      fo.append(el("div", { class: "rel-label" + (m.unmapped ? " unmapped" : ""), onclick: toggle },
        el("div", { class: "rel-label-name" },
          el("span", { class: "rel-caret" + (ln.open ? " open" : "") }, "▸"), m.name),
        el("div", { class: "rel-label-meta" },
          `${m.total} ticket${m.total === 1 ? "" : "s"} · ${m.devs.length} ${m.devs.length === 1 ? "person" : "people"}`),
        stageBar(m.stats, m.total, 170),
        prdLine(m.prd) ? el("div", { class: "rel-label-prd" }, "PRD ",
          prdLine(m.prd).map(([k, t], i) => el("span", { class: "rel-prd-t-" + k }, (i ? " · " : "") + t))) : null));
      svg.append(fo);
      svg.append(s("line", { x1: GUTTER, x2: tx - 36, y1: cy, y2: cy, class: "rel-leader" }));

      if (ln.open && m.devs.length) {
        // the fan: one ring per person, beside the manager, a spoke to each
        const n = m.devs.length;
        const dx = fanRight ? tx + 150 : tx - 150;
        m.devs.forEach((d, j) => {
          const dy = ln.top + 20 + DEV_H / 2 + j * DEV_H + (ln.h - 28 - n * DEV_H) / 2;
          const sx = tx + (fanRight ? 30 : -30);
          svg.append(s("path", { d: `M ${sx} ${cy} C ${(sx + dx) / 2} ${cy}, ${(sx + dx) / 2} ${dy}, ${dx + (fanRight ? -17 : 17)} ${dy}`,
                                 class: "rel-link rel-enter", stroke: d.colour }));
          const focused = state.focus && state.focus.kind === "dev" && state.focus.name === d.name &&
                          state.focus.manager === m.name;
          const dg = ring(dx, dy, 15, d, { width: 4, small: true, cls: "rel-dev" + (focused ? " focused" : ""),
            onclick: (e) => { e.stopPropagation(); state.focus = { kind: "dev", manager: m.name, name: d.name }; render(true); } });
          dg.classList.add("rel-enter");
          dg.style.animationDelay = (j * 25) + "ms";
          svg.append(dg);
          if (d.epics && d.epics.length) {
            const beads = prdBeads(dx, dy, 22, d.epics, fanRight ? 1 : -1);
            beads.classList.add("rel-enter");
            svg.append(beads);
          }
          const lx = fanRight ? dx + 24 : dx - 24;
          const name = s("text", { x: lx, y: dy - 1, class: "rel-dev-name" + (fanRight ? "" : " end") }, d.name);
          const parts = [];
          STAGES.forEach((st, k) => {
            if (k) parts.push(" · ");
            parts.push(s("tspan", { class: "rel-t-" + st }, `${d.stats[st]} ${{ todo: "to do", dev: "in progress", verify: "with QA", done: "done" }[st]}`));
          });
          if (d.stuck) parts.push(s("tspan", { class: "rel-t-stuck" }, `  · ${d.stuck} stuck`));
          const pl = prdLine(d.prd);
          if (pl) {
            parts.push(s("tspan", { class: "rel-t-prd" }, "  · PRD "));
            pl.forEach(([k, t], i) => parts.push(s("tspan", { class: "rel-prd-t-" + k }, (i ? " · " : "") + t)));
          }
          const sub = s("text", { x: lx, y: dy + 12, class: "rel-dev-sub" + (fanRight ? "" : " end") }, parts);
          name.classList.add("rel-enter"); sub.classList.add("rel-enter");
          svg.append(name, sub);
        });
      }
      const focused = state.focus && state.focus.kind === "manager" && state.focus.name === m.name;
      svg.append(ring(tx, cy, 26, m, { width: 7, cls: "rel-mgr" + (focused ? " focused" : "") + (m.unmapped ? " unmapped" : ""),
                                       onclick: toggle }));
      const side = fanRight || !ln.open ? tx - 40 : tx + 40;
      svg.append(s("text", { x: side, y: cy + 4, class: "rel-ring-pct" + (side < tx ? " end" : "") },
                   m.total ? pct(m.completion) : "—"));
    });
    return svg;
  }

  function setup(rel) {
    // Nobody's manager is known: say why, and who is waiting to be placed.
    const org = data.org || {};
    const byTeam = {};
    for (const p of rel.unmapped_people) (byTeam[p.team || "No Jira team"] ||= []).push(p);
    return el("section", { class: "rel-setup" },
      el("div", { class: "rel-section-title" }, "Managers unknown",
        el("span", { class: "rel-hint" },
          org.error ? org.error + ". " : "",
          `${rel.unmapped_people.length} people have tickets in ${rel.name}; their managers appear as rings once the org chart answers.`)),
      el("div", { class: "rel-setup-teams" }, Object.entries(byTeam).map(([team, ps]) =>
        el("div", { class: "rel-setup-team" },
          el("div", { class: "rel-setup-team-name" }, team),
          ps.map((p) => el("div", { class: "rel-setup-person" }, p.name, el("span", { class: "rel-count" }, p.tickets)))))));
  }

  // ------------------------------------------------------------- QA owners
  function qaStrip(rel) {
    if (!rel.qa.length) return null;
    const max = Math.max(...rel.qa.map((q) => q.count));
    return el("section", { class: "rel-qa" },
      el("div", { class: "rel-section-title" }, "With QA",
        el("span", { class: "rel-hint" }, "tickets waiting on verification, by the ticket's QA owner")),
      el("div", { class: "rel-qa-row" }, rel.qa.map((q) => {
        const size = 34 + Math.round(22 * q.count / max);
        const focused = state.focus && state.focus.kind === "qa" && state.focus.name === q.name;
        const heat = q.oldest === null ? 0 : Math.min(1, q.oldest / 20);
        return el("button", {
          class: "rel-qa-chip" + (focused ? " focused" : "") + (q.initials === "?" ? " unset" : ""),
          onclick: () => { state.focus = { kind: "qa", name: q.name }; render(true); },
          title: `${q.name}: ${q.count} to verify` + (q.oldest !== null ? `, oldest waiting ${q.oldest} days` : ""),
        },
          el("span", { class: "rel-qa-bubble", style: `width:${size}px;height:${size}px;` +
                       `border-color:${riskHsl(heat)}` },
            el("b", {}, q.count)),
          el("span", { class: "rel-qa-name" }, q.name));
      })));
  }

  // ------------------------------------------------------------- the board
  function findFocus(rel) {
    const f = state.focus;
    if (!f) return null;
    if (f.kind === "qa") {
      const q = rel.qa.find((q) => q.name === f.name);
      return q && { title: q.name, sub: "QA owner · tickets waiting on verification", tickets: q.tickets, qa: true };
    }
    const m = rel.managers.find((m) => m.name === f.manager);
    if (!m) return null;
    if (f.kind === "manager") {
      return { title: m.name, sub: (m.unmapped ? "People no manager lists yet" : "Manager") +
               ` · ${m.devs.length} people · ${riskWord(m.risk)}`, group: m,
               tickets: m.devs.flatMap((d) => d.tickets) };
    }
    const d = m.devs.find((d) => d.name === f.name);
    return d && { title: d.name, sub: `${m.name} · ${riskWord(d.risk)}`, group: d, tickets: d.tickets };
  }

  function viaText(t) {
    const field = t.worker === t.owner ? "Owner" : "Engineering Contact";
    return t.assignee === "Unassigned"
      ? `No assignee: shown under its ${field}, ${t.worker}`
      : `Shown under ${t.worker} (${field}): assignee ${t.assignee} is not an engineer on the org chart`;
  }

  function card(t, qaView) {
    return el("article", { class: "rel-card" + (t.stuck ? " stuck" : "") + (t.key === state.ticket ? " linked" : ""),
                           "data-key": t.key },
      el("div", { class: "rel-card-top" },
        t.url ? el("a", { href: t.url, target: "_blank", rel: "noopener", class: "rel-key" }, t.key)
              : el("span", { class: "rel-key" }, t.key),
        el("span", { class: "rel-type rel-type-" + (t.type || "").toLowerCase().replace(/[^a-z]+/g, "-") }, t.type),
        t.days !== null ? el("span", { class: "rel-days" + (t.stuck ? " stuck" : ""),
                                       title: "days since its Jira status category (to do, in progress, done) last changed" }, `${t.days}d`) : null),
      el("div", { class: "rel-card-sum" }, t.summary),
      t.worker ? el("div", { class: "rel-card-via rel-hint" }, viaText(t)) : null,
      t.parent ? el("div", { class: "rel-card-parent", title: t.parent_summary }, "↳ " + t.parent + (t.parent_summary ? " · " + t.parent_summary : "")) : null,
      el("div", { class: "rel-card-foot" },
        el("span", { class: "rel-status" }, t.status),
        qaView ? el("span", { class: "rel-who" }, "dev: " + (t.worker || t.assignee))
               : (t.stage === "verify" ? el("span", { class: "rel-who qa" + (t.qa ? "" : " unset") },
                                            "QA: " + (t.qa || "not set")) : null),
        t.prd ? el("span", { class: "rel-prd-chip rel-prd-chip-" + t.prd,
                              title: t.prd_files.length ? t.prd_files.join("\n") : PRD_WORD[t.prd] },
                   { signed: "✓ PRD signed off", uploaded: "PRD uploaded · not signed", missing: "No PRD" }[t.prd]) : null,
        t.mrs.map((mr) => el("a", { href: mr.url, target: "_blank", rel: "noopener",
                                    class: "rel-mr rel-mr-" + (mr.draft ? "draft" : mr.state),
                                    title: mr.title }, "!" + mr.iid))));
  }

  function board(rel) {
    const f = findFocus(rel);
    if (!f) {
      return el("section", { class: "rel-board empty" },
        el("p", { class: "rel-hint" }, "Click a ring to open a manager's people; click a person or a QA owner for their tickets."));
    }
    const cols = f.qa ? ["verify"] : STAGES;
    return el("section", { class: "rel-board" },
      el("div", { class: "rel-board-head" },
        el("div", {},
          el("div", { class: "rel-board-title" }, f.title),
          el("div", { class: "rel-hint" }, f.sub)),
        f.group ? el("div", { class: "rel-board-stats" },
          el("span", { class: "rel-risk", style: `background:${f.group.colour}` }, riskWord(f.group.risk)),
          `${pct(f.group.completion)} progress`,
          f.group.reasons && f.group.reasons.length && f.group.risk >= 0.25
            ? el("span", { class: "rel-hint" }, " · " + f.group.reasons.join(", ")) : null) : null,
        el("button", { class: "link-btn", onclick: () => { state.focus = null; state.ticket = null; render(); } }, "close ✕")),
      el("div", { class: "rel-cols cols-" + cols.length }, cols.map((st) => {
        const ts = f.tickets.filter((t) => t.stage === st);
        return el("div", { class: "rel-col" },
          el("div", { class: "rel-col-head rel-col-" + st }, STAGE_LABEL[st], el("span", { class: "rel-count" }, ts.length)),
          ts.length ? ts.map((t) => card(t, f.qa)) : el("div", { class: "rel-col-empty" }, "—"));
      })));
  }

  // ------------------------------------------------------------- the page
  function header(rel) {
    const o = rel.overall;
    const big = s("svg", { viewBox: "0 0 80 80", class: "rel-donut" });
    big.append(ring(40, 40, 32, { ...o, name: rel.name, initials: pct(o.completion) }, { width: 8 }));
    return el("section", { class: "rel-head" },
      big,
      el("div", { class: "rel-head-main" },
        el("div", { class: "rel-title" }, rel.name,
          el("span", { class: "rel-risk", style: `background:${o.colour}` }, riskWord(o.risk)),
          rel.released ? el("span", { class: "badge" }, "released") : null),
        el("div", { class: "rel-hint" },
          `${fmtDate((rel.milestones[0] || {}).date, true)} → ${fmtDate((rel.milestones[4] || {}).date, true)}`,
          rel.next ? ` · ${rel.next.days === 0 ? "today" : rel.next.days + " day" + (rel.next.days === 1 ? "" : "s") + " to"} ${rel.next.label}` : ""),
        el("div", { class: "rel-head-bar" }, stageBar(o.stats, o.total, 320),
          el("span", { class: "rel-legend" }, STAGES.map((st) =>
            el("span", { class: "rel-legend-item" }, el("i", { class: "rel-dot rel-bar-" + st }),
               `${STAGE_LABEL[st]} ${o.stats[st]}`))))),
      el("div", { class: "rel-head-side" },
        el("div", { class: "rel-big" }, o.total, el("small", {}, " tickets")),
        o.stuck ? el("div", { class: "rel-hint" }, `${o.stuck} not moved for 10+ days`) : null,
        prdLine(rel.prd) ? el("div", { class: "rel-hint rel-label-prd" }, `${rel.prd.signed + rel.prd.uploaded + rel.prd.missing} epics · PRD `,
          prdLine(rel.prd).map(([k, t], i) => el("span", { class: "rel-prd-t-" + k }, (i ? " · " : "") + t))) : null,
        rel.jira_url ? el("a", { href: rel.jira_url, target: "_blank", rel: "noopener" }, "Jira release report ↗") : null,
        refreshButton()));
  }

  function notices(rel) {
    const out = [];
    if (data.error) out.push(el("div", { class: "flash bad" }, data.error));
    if (rel.error) out.push(el("div", { class: "flash bad" }, rel.error));
    if (data.loading) out.push(el("div", { class: "flash" }, "Reading Jira… this page fills in by itself."));
    if (rel.phases_error) {
      out.push(el("div", { class: "flash bad" }, "Could not read the release's Phases from Jira: " + rel.phases_error));
    }
    if (rel.missing_milestones.length) {
      out.push(el("div", { class: "flash" }, `No date for ${rel.missing_milestones.join(", ")}: add it to the Phases on the `,
        rel.jira_url ? el("a", { href: rel.jira_url.replace("/tab/release-report-all-issues", ""), target: "_blank", rel: "noopener" }, "Jira release page")
                     : "Jira release page",
        ", or enter it under ", el("a", { href: "/settings#releases" }, "Settings → Releases"), "."));
    }
    if (rel.managers.length && data.org && data.org.error) {
      out.push(el("div", { class: "flash" }, "Org chart: " + data.org.error + " — showing the last one read."));
    }
    return out;
  }

  // ----------------------------------------------------------------- legend
  // "How to read the circles": drawn with the same ring() and prdBeads() as the
  // timeline, so every example looks exactly like the real thing.
  function sample(name, initials, stats, risk, reasons) {
    const total = STAGES.reduce((n, st) => n + (stats[st] || 0), 0);
    const w = { todo: 0, dev: 0.35, verify: 0.75, done: 1 };   // releases.STAGE_WEIGHT
    const completion = STAGES.reduce((c, st) => c + w[st] * (stats[st] || 0), 0) / total;
    return { name, initials, stats, total, completion, risk, colour: riskHsl(risk), reasons, stuck: 0, no_mr: 0 };
  }
  function marker(svg, x, y, n) {
    svg.append(s("circle", { cx: x, cy: y, r: 8.5, class: "rel-howto-badge" }));
    svg.append(s("text", { x, y: y + 3.6, class: "rel-howto-badge-t" }, String(n)));
  }
  function pointer(svg, x1, y1, x2, y2, n) {
    svg.append(s("line", { x1, y1, x2, y2, class: "rel-howto-lead" }));
    svg.append(s("circle", { cx: x1, cy: y1, r: 2.2, class: "rel-howto-tip" }));
    marker(svg, x2, y2, n);
  }

  function anatomy() {
    const svg = s("svg", { viewBox: "0 0 300 230", class: "rel-howto-svg", role: "img",
                           "aria-label": "An example person's circle with its parts numbered 1 to 6" });
    const cx = 128, cy = 128, r = 52;
    const g = sample("Example person", "AB", { todo: 3, dev: 4, verify: 2, done: 1 }, 0.62,
                     ["to do near feature freeze"]);
    svg.append(ring(cx, cy, r, g, { width: 12, static: true }));
    svg.append(prdBeads(cx, cy, r + 26, [
      { key: "EPIC-1", summary: "an epic", prd: "signed", status: "In Progress", files: [] },
      { key: "EPIC-2", summary: "an epic", prd: "uploaded", status: "Backlog", files: [] },
      { key: "EPIC-3", summary: "an epic", prd: "missing", status: "Backlog", files: [] }], 1));
    const at = (turn, rad) => [cx + rad * Math.cos(2 * Math.PI * turn - Math.PI / 2),
                               cy + rad * Math.sin(2 * Math.PI * turn - Math.PI / 2)];
    let [x, y] = at(g.completion / 2, r);          pointer(svg, x, y, 262, 52, 1);   // the arc
    [x, y] = at(g.completion * 0.9, r);            pointer(svg, x, y, 262, 128, 2);  // its colour
    [x, y] = at(0.8, r - 13.5);                    pointer(svg, x, y, 24, 92, 3);    // thin inner ring
    [x, y] = at(0.62, r + 10);                     pointer(svg, x, y, 30, 210, 4);   // glow
    pointer(svg, cx + 29, cy - 72, 262, 14, 5);                                      // the dots
    pointer(svg, cx + 6, cy + 8, 262, 210, 6);                                       // the face
    return svg;
  }

  function keyItem(n, title, ...body) {
    return el("li", {}, el("span", { class: "rel-howto-num", "aria-hidden": "true" }, String(n)),
      el("div", {}, el("b", {}, title), " ", ...body));
  }

  // risk bands as riskWord() names them: below .25, .5, .75, and above
  const BANDS = [
    ["On track", 0.1, { todo: 1, dev: 3, verify: 3, done: 3 }, "moving, and ahead of the calendar"],
    ["Watch", 0.38, { todo: 2, dev: 5, verify: 2, done: 1 }, "a little behind; keep an eye on it"],
    ["At risk", 0.62, { todo: 6, dev: 3, verify: 1, done: 0 }, "much not started as a freeze nears"],
    ["Critical", 0.92, { todo: 9, dev: 1, verify: 0, done: 0 }, "a freeze is close and work has not begun"],
  ];
  function riskScale() {
    return el("div", { class: "rel-howto-risk" },
      el("div", { class: "rel-howto-bands", "aria-hidden": "true" },
        BANDS.map(([word], k) => el("span", { style: `background:${riskHsl(k * 0.25 + 0.125)}` }, word))),
      el("div", { class: "rel-howto-examples" }, BANDS.map(([word, risk, stats, why]) => {
        const svg = s("svg", { viewBox: "0 0 64 64", class: "rel-howto-mini", "aria-hidden": "true" });
        svg.append(ring(32, 32, 20, sample(word, "", stats, risk, [why]), { width: 6, small: true, static: true }));
        return el("figure", {}, svg,
          el("figcaption", {}, el("b", { style: `color:${riskHsl(risk)}` }, word), el("br"), why));
      })));
  }

  let legendOpen = true;   // storage can be blocked (site data off): then open on every visit
  try { legendOpen = localStorage.getItem("radar.releases.legend") !== "closed"; } catch (_) { /* keep open */ }
  function legend(rel) {
    const toggle = () => {
      legendOpen = !legendOpen;
      try { localStorage.setItem("radar.releases.legend", legendOpen ? "open" : "closed"); } catch (_) { /* this visit only */ }
      render();
      const b = app.querySelector(".rel-howto-toggle");
      if (b) b.focus();
    };
    const head = el("button", { type: "button", class: "rel-howto-toggle", onclick: toggle,
                                "aria-expanded": legendOpen ? "true" : "false" },
      el("span", { class: "rel-caret" + (legendOpen ? " open" : "") }, "▸"),
      " How to read the circles",
      legendOpen ? null : el("span", { class: "rel-hint" },
        "  · arc = progress · colour = risk · thin ring = stages · dots = PRDs"));
    if (!legendOpen) return el("div", { class: "rel-howto closed" }, head);

    const stageKey = STAGES.map((st) => el("span", { class: "rel-legend-item" },
      el("i", { class: "rel-dot rel-bar-" + st }), STAGE_LABEL[st]));
    const prdKey = ["signed", "uploaded", "missing"].map((k) => el("span", { class: "rel-legend-item" },
      el("i", { class: "rel-dot rel-prd-dot-" + k }),
      { signed: "PRD signed off", uploaded: "PRD uploaded, not signed", missing: "no PRD yet" }[k]));
    const abbrev = (rel.milestones || []).map((m, k) => el("span", { class: "rel-howto-ms" },
      (k ? " · " : ""), el("b", {}, m.short), " " + m.label));

    return el("div", { class: "rel-howto" }, head,
      el("div", { class: "rel-howto-grid" },
        el("section", { class: "rel-howto-col" },
          el("h4", {}, "Circles on the timeline: managers and their people"),
          el("div", { class: "rel-howto-anatomy" }, anatomy(),
            el("ol", { class: "rel-howto-list" },
              keyItem(1, "The thick arc: progress.",
                "It grows clockwise from the top. A ticket counts 0% to do, 35% in progress, 75% with QA, 100% done; a full circle means everything is done, and no progress yet leaves just a dot at the top."),
              keyItem(2, "Its colour: the risk.",
                "Green is on track; yellow, orange and red mean more and more trouble (scale on the right)."),
              keyItem(3, "The thin inner ring: where the tickets are.",
                "Split by stage, in the same colours as the counts beside each name: ", stageKey),
              keyItem(4, "A pulsing glow: at risk or critical.",
                "Look at these first."),
              keyItem(5, "Dots above a person: their epics.",
                "One dot per epic (up to 7, then “+N”); hover for its PRD file and status, click to open it in Jira: ", prdKey),
              keyItem(6, "Initials: who.",
                "The big circles on the Today line are managers. Click one to fan out their people as smaller circles like this one; click a person for their tickets.")))),
        el("section", { class: "rel-howto-col" },
          el("h4", {}, "Colour is risk"),
          riskScale(),
          el("p", { class: "rel-howto-p" },
            "Risk goes up when a freeze date is close and tickets are still to do or not yet with QA, when ",
            "progress is behind what the calendar says it should be, and when tickets are ",
            el("b", { class: "rel-t-stuck" }, "stuck"),
            " (in progress or with QA, with no Jira status-category change for 10+ days). The same tickets ",
            "carry more risk as the dates get closer. Without a kick-off date there is no calendar, so ",
            "everything shows green. Hover or tab to any circle to see its reasons."),
          el("h4", {}, "The rest of the picture"),
          el("ul", { class: "rel-howto-rest" },
            el("li", {}, el("i", { class: "rel-howto-today" }), "Dashed blue line: ", el("b", {}, "Today"),
              ". All managers hang on it: one release calendar for everybody."),
            abbrev.length ? el("li", {}, "Milestones along the top: ", abbrev, ".") : null,
            el("li", {}, el("i", { class: "rel-howto-spoke" }), "The curve to each person is coloured by ",
              el("b", {}, "their"), " risk."),
            el("li", {}, el("b", {}, "31%"), " beside a manager: their team's progress."),
            el("li", {}, el("span", { class: "rel-howto-bar" }, STAGES.map((st) => el("i", { class: "rel-bar-" + st }))),
              "The bar under a manager's name: their tickets by stage, like the thin ring."),
            el("li", {}, "The circle at the top left is the whole release, the same way: arc, colour and stages."),
            el("li", {}, el("b", {}, "With QA"), ": one bubble per QA owner. Its size is how many tickets wait on them; ",
              "its border goes green to red as the oldest waits 0 to 20+ days; dashed means no QA owner is set."),
            el("li", {}, el("b", {}, "Not mapped"), ": tickets with no assignee, or whose person has no manager on the org chart or in Settings."),
            el("li", {}, "An epic assigned to someone who is not an engineer (an executive, a product manager) is shown under its ",
              el("b", {}, "Owner"), " or ", el("b", {}, "Engineering Contact"), "; its card says so.")))));
  }

  function render(scroll) {
    hideTip();
    const rels = data.releases || [];
    if (!rels.length) { app.replaceChildren(el("p", { class: "rel-hint" }, "No releases tracked.")); return; }
    if (pendingLink) applyLink(rels);
    if (state.release === null || state.release >= rels.length) {
      const cur = rels.findIndex((r) => r.current);
      const live = rels.findIndex((r) => r.today_pos !== null && r.today_pos >= 0 && r.today_pos <= 1);
      state.release = cur >= 0 ? cur : live >= 0 ? live : 0;
    }
    const rel = rels[state.release];
    syncLink(rel);
    const tabs = rels.length > 1 ? el("nav", { class: "rel-tabs" }, rels.map((r, i) =>
      el("button", { class: "rel-tab" + (i === state.release ? " active" : ""),
                     onclick: () => { state.release = i; state.open.clear(); state.focus = null;
                                      state.ticket = null; state.milestone = null; render(); } },
        el("i", { class: "rel-dot", style: `background:${r.overall.colour}` }), r.name))) : null;
    app.replaceChildren(...[
      tabs,
      ...notices(rel),
      header(rel),
      el("section", { class: "rel-canvas" }, timeline(rel), legend(rel)),
      rel.managers.length ? null : setup(rel),
      qaStrip(rel),
      board(rel),
      el("div", { class: "rel-foot rel-hint" },
        data.checked_at ? `Read from Jira ${new Date(data.checked_at).toLocaleTimeString()} · every ${data.poll_minutes} min` : "",
        data.org && data.org.source === "ekb" && data.org.as_of ? ` · org chart from EKB, as of ${String(data.org.as_of).slice(0, 10)}` : ""),
    ].filter(Boolean));
    if (scroll) {
      const b = app.querySelector(".rel-board");
      if (b) b.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
    if (scrollToTicket) {
      scrollToTicket = false;
      const c = app.querySelector(".rel-card.linked");
      if (c) c.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }

  // "Refresh from Jira": read Jira again now, after an edit there
  let refreshing = false, refreshStarted = 0, refreshNote = "", refreshTimer = null;
  function refreshLabel() {
    if (!refreshing) return "↻ Refresh from Jira";
    const secs = Math.round((Date.now() - refreshStarted) / 1000);
    return `Reading Jira… ${secs}s`;
  }
  function refreshButton() {
    const since = data.checked_at ? new Date(data.checked_at).toLocaleTimeString() : "";
    return el("div", { class: "rel-refresh-box" },
      el("button", { type: "button", class: "rel-refresh", disabled: refreshing ? "" : null,
                     title: `Read Jira again now, after a change there (it is also read every ${data.poll_minutes} min). ` +
                            "Who reports to whom comes from EKB's org chart, which keeps its own schedule.",
                     onclick: refreshNow }, refreshLabel()),
      el("div", { class: "rel-refresh-note" + (refreshNote.startsWith("✓") ? " ok" : refreshNote ? " bad" : ""),
                  role: "status", "aria-live": "polite" },
        refreshNote || (data.loading ? "first read of Jira under way…" : since ? `read ${since}` : "")));
  }

  async function refreshNow() {
    refreshing = true; refreshStarted = Date.now(); refreshNote = data.loading
      ? "waiting for the read under way, then reading again" : "";
    render();
    refreshTimer = setInterval(() => {
      const b = app.querySelector(".rel-refresh");
      if (b) b.textContent = refreshLabel();
    }, 1000);
    try {
      const csrf = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
      const r = await fetch("/releases/refresh", {
        method: "POST", headers: { Accept: "application/json", "X-CSRF-Token": csrf } });
      if (r.ok) {
        data = await r.json();
        refreshNote = r.status === 202 ? "Jira is slow: still reading, the page updates on its own"
          : `✓ updated ${new Date().toLocaleTimeString()}`;
      } else {
        let detail = "";
        try { detail = (await r.json()).detail || ""; } catch (_) { /* not JSON */ }
        refreshNote = r.status === 401 ? "signed out: reload the page to sign in"
          : r.status === 403 ? (detail || "refused") : `failed (${detail || r.status}): try again`;
      }
    } catch (_) { refreshNote = "could not reach radar: try again"; }
    clearInterval(refreshTimer);
    refreshing = false; render();
    const b = app.querySelector(".rel-refresh");
    if (b) b.focus();
  }

  async function reload() {
    if (refreshing) return;
    try {
      const r = await fetch("/releases/data", { headers: { Accept: "application/json" } });
      if (r.ok) {
        data = await r.json();
        if (refreshNote && !refreshNote.startsWith("✓")) refreshNote = "";   // a later read worked
        render();
      }
    } catch (_) { /* keep what is on screen */ }
  }

  render();
  setInterval(reload, (data.loading ? 0.25 : 2) * 60 * 1000);
  if (data.loading) setTimeout(reload, 8000);
})();
