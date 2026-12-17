// The Settings page: a form per config.yaml block, built from the schema the
// server sends (radar/settings.py SECTIONS). Each editor starts from the value
// in the file and gives back that value with its known fields changed, so keys
// the form does not know survive a save. Plain DOM, no framework.
(function () {
  "use strict";

  const data = JSON.parse(document.getElementById("settings-data").textContent);
  const csrf = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
  const YAML = "__yaml__";

  // ------------------------------------------------------------------ helpers

  function h(tag, attrs, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "text") el.textContent = v;
      else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else el.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat()) {
      if (kid === null || kid === undefined || kid === false) continue;
      el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return el;
  }

  const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
  const empty = (v) =>
    v === undefined || v === null || v === "" ||
    (Array.isArray(v) && v.length === 0) || (isObj(v) && Object.keys(v).length === 0);
  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  const clone = (v) => (v === undefined ? undefined : JSON.parse(JSON.stringify(v)));

  let onChange = () => {};
  const changed = () => onChange();

  function label(field, control, extra) {
    return h("label", { class: "field field-" + field.type },
      h("span", { class: "field-label" }, field.label, field.required ? h("span", { class: "req", text: " *" }) : null),
      control,
      extra || null,
      field.help ? h("span", { class: "field-help", text: field.help }) : null,
      field.default !== undefined && field.default !== null && field.type !== "bool"
        ? h("span", { class: "field-default", text: "default: " + String(field.default) }) : null);
  }

  // ------------------------------------------------------------------ editors
  // Each returns {el, get}; get() is the value to write, undefined to leave the
  // key out (its default applies).

  function editor(field, value) {
    switch (field.type) {
      case "str": return scalar(field, value, "text");
      case "int": case "float": return scalar(field, value, "number");
      case "text": return textBox(field, value);
      case "bool": return checkbox(field, value);
      case "choice": return choice(field, value);
      case "list": return field.choices ? checkList(field, value) : lines(field, value);
      case "map": return mapEditor(field, value);
      case "yaml": return yamlBox(field, value);
      case "object": return objectEditor(field, value, true);
      case "objects": return listEditor(field, value);
      case "keyed": return keyedEditor(field, value);
      case "stages": return stagesEditor(field, value);
      default: return yamlBox(field, { [YAML]: JSON.stringify(value) });
    }
  }

  function scalar(field, value, kind) {
    const input = h("input", {
      type: "text", inputmode: kind === "number" ? "decimal" : null,
      value: value === undefined || value === null ? "" : String(value),
      placeholder: field.default !== undefined && field.default !== null ? String(field.default) : "",
      oninput: changed,
    });
    return {
      el: label(field, input),
      get() {
        const t = input.value.trim();
        if (t === "") return undefined;
        if (kind === "number") {
          const n = Number(t);
          input.classList.toggle("invalid", !Number.isFinite(n) || (field.type === "int" && !Number.isInteger(n)));
          return Number.isFinite(n) ? n : t; // the server says what is wrong with it
        }
        return t;
      },
    };
  }

  function textBox(field, value) {
    const ta = h("textarea", { rows: 3, class: "code", spellcheck: "false", oninput: changed });
    ta.value = value === undefined || value === null ? "" : String(value);
    return { el: label(field, ta), get: () => (ta.value.trim() === "" ? undefined : ta.value.trim()) };
  }

  function checkbox(field, value) {
    const box = h("input", { type: "checkbox", onchange: changed });
    box.checked = value === undefined || value === null ? !!field.default : !!value;
    const present = value !== undefined && value !== null;
    return {
      el: h("label", { class: "field field-bool" }, box, " ", h("span", { class: "field-label" }, field.label),
        field.help ? h("span", { class: "field-help", text: field.help }) : null),
      // a bool the file never set, left at its default, stays out of the file
      get: () => (!present && box.checked === !!field.default ? undefined : box.checked),
    };
  }

  function choice(field, value) {
    const sel = h("select", { onchange: changed },
      h("option", { value: "", text: field.default ? `(default: ${field.default})` : "(not set)" }),
      field.choices.map((c) => h("option", { value: c, text: c })));
    sel.value = value === undefined || value === null ? "" : String(value);
    return { el: label(field, sel), get: () => (sel.value === "" ? undefined : sel.value) };
  }

  function asList(value) {
    if (value === undefined || value === null || value === "") return [];
    return Array.isArray(value) ? value.map(String) : [String(value)];
  }

  function lines(field, value) {
    const ta = h("textarea", { rows: Math.min(8, Math.max(2, asList(value).length + 1)), class: "code", spellcheck: "false", oninput: changed });
    ta.value = asList(value).join("\n");
    return {
      el: label(field, ta, h("span", { class: "field-help", text: "One per line." })),
      get() {
        const out = ta.value.split("\n").map((s) => s.trim()).filter(Boolean);
        if (!out.length) return undefined;
        // a single string written as one stays one (`context: jira`)
        return typeof value === "string" && out.length === 1 ? out[0] : out;
      },
    };
  }

  function checkList(field, value) {
    const have = asList(value);
    const boxes = field.choices.map((c) => {
      const b = h("input", { type: "checkbox", value: c, onchange: changed });
      b.checked = have.includes(c);
      return h("label", { class: "check" }, b, " " + c);
    });
    return {
      el: label(field, h("div", { class: "checks" }, boxes)),
      get() {
        const out = boxes.map((l) => l.querySelector("input")).filter((b) => b.checked).map((b) => b.value);
        if (!out.length) return undefined;
        return typeof value === "string" && out.length === 1 ? out[0] : out;
      },
    };
  }

  function mapEditor(field, value) {
    const rows = h("div", { class: "map-rows" });
    function row(k, v) {
      const key = h("input", { type: "text", value: k, placeholder: "name", oninput: changed });
      const val = h("input", { type: "text", value: v, placeholder: "value", oninput: changed });
      const r = h("div", { class: "map-row" }, key, val,
        h("button", { type: "button", class: "small", text: "✕", title: "remove", onclick: () => { r.remove(); changed(); } }));
      r._get = () => [key.value.trim(), val.value];
      rows.append(r);
    }
    for (const [k, v] of Object.entries(isObj(value) ? value : {})) row(k, v === null ? "" : String(v));
    const add = h("button", { type: "button", class: "small", text: "+ add", onclick: () => { row("", ""); changed(); } });
    return {
      el: label(field, h("div", {}, rows, add)),
      get() {
        const out = {};
        for (const r of rows.children) { const [k, v] = r._get(); if (k) out[k] = v; }
        return Object.keys(out).length ? out : undefined;
      },
    };
  }

  function yamlBox(field, value) {
    const text = isObj(value) && YAML in value ? value[YAML] : "";
    const ta = h("textarea", { rows: Math.min(14, Math.max(3, text.split("\n").length + 1)), class: "code", spellcheck: "false", oninput: changed });
    ta.value = text;
    return {
      el: label(field, ta, h("span", { class: "field-help", text: "YAML." })),
      get: () => (ta.value.trim() === "" ? undefined : { [YAML]: ta.value }),
    };
  }

  // The fields of one mapping, grouped under small headings when the schema
  // groups them (a skill's), over a copy of the original so unknown keys stay.
  function fieldsOf(fields, value) {
    const original = isObj(value) ? value : {};
    const wrap = h("div", { class: "object-fields" });
    const parts = [];
    let group = null, box = wrap;
    for (const f of fields) {
      if ((f.group || null) !== group) {
        group = f.group || null;
        box = group ? h("fieldset", { class: "group" }, h("legend", { text: group })) : wrap;
        if (group) wrap.append(box);
      }
      const ed = editor(f, original[f.key]);
      box.append(ed.el);
      parts.push([f, ed]);
    }
    const unknown = Object.keys(original).filter((k) => !fields.some((f) => f.key === k));
    if (unknown.length) wrap.append(h("p", { class: "field-help", text: "Also in the file, kept as written: " + unknown.join(", ") }));
    return {
      el: wrap,
      get() {
        const out = clone(original);
        for (const [f, ed] of parts) {
          const v = ed.get();
          if (v === undefined || empty(v)) delete out[f.key];
          else out[f.key] = v;
        }
        return out;
      },
    };
  }

  function objectEditor(field, value, nested) {
    const inner = fieldsOf(field.fields, value);
    const el = nested
      ? h("fieldset", { class: "object" }, h("legend", { text: field.label }),
          field.help ? h("p", { class: "field-help", text: field.help }) : null, inner.el)
      : inner.el;
    return { el, get: () => { const v = inner.get(); return empty(v) ? undefined : v; } };
  }

  function titleOf(field, item, i) {
    const key = field.title_key;
    let v = key && isObj(item) ? item[key] : item;
    if (isObj(v)) v = Object.keys(v).length ? Object.entries(v).map(([k, x]) => `${k}: ${x}`).join(", ") : "(default: everything)";
    return (v === undefined || v === null || v === "" ? `#${i + 1}` : String(v));
  }

  function listEditor(field, value) {
    const items = h("div", { class: "items" });
    const scalarKey = field.scalar;
    function item(v, open) {
      const original = scalarKey && !isObj(v) ? { [scalarKey]: v } : v;
      const inner = fieldsOf(field.fields, original);
      const summary = h("summary", {});
      const card = h("details", { class: "item" }, summary, inner.el);
      if (open) card.open = true;
      const refresh = () => {
        const cur = inner.get();
        const idx = [...items.children].indexOf(card);
        summary.replaceChildren(...[
          h("span", { class: "item-title", text: titleOf(field, cur, idx) }),
          isObj(cur) && cur.enabled === false ? h("span", { class: "badge muted", text: "disabled" }) : null,
          isObj(cur) && cur.pipeline ? h("span", { class: "badge", text: "pipeline" }) : null,
          h("span", { class: "item-tools" },
            h("button", { type: "button", class: "small", text: "↑", title: "move up", onclick: (e) => { e.preventDefault(); if (card.previousSibling) { items.insertBefore(card, card.previousSibling); changed(); } } }),
            h("button", { type: "button", class: "small", text: "↓", title: "move down", onclick: (e) => { e.preventDefault(); if (card.nextSibling) { items.insertBefore(card.nextSibling, card); changed(); } } }),
            h("button", { type: "button", class: "small danger", text: "remove", onclick: (e) => { e.preventDefault(); card.remove(); changed(); } })),
        ].filter(Boolean));
      };
      card._get = () => {
        const cur = inner.get();
        if (scalarKey && isObj(cur) && Object.keys(cur).length === 1 && cur[scalarKey] !== undefined) return cur[scalarKey];
        return cur;
      };
      card._refresh = refresh;
      card.addEventListener("input", refresh);
      card.addEventListener("change", refresh);
      items.append(card);
      refresh();
    }
    (Array.isArray(value) ? value : []).forEach((v) => item(v, false));
    const add = h("button", { type: "button", text: "+ add " + (field.item_label || "entry"), onclick: () => { item({}, true); changed(); } });
    const el = h("div", { class: "list-editor" },
      field.label && field.type === "objects" && field.key ? h("div", { class: "field-label", text: field.label }) : null,
      field.help && field.key ? h("p", { class: "field-help", text: field.help }) : null,
      items, add);
    return {
      el,
      get() {
        [...items.children].forEach((c) => c._refresh());
        const out = [...items.children].map((c) => c._get()).filter((v) => !empty(v));
        return out.length ? out : undefined;
      },
    };
  }

  function keyedEditor(field, value) {
    const items = h("div", { class: "items" });
    function item(name, v, open) {
      const nameIn = h("input", { type: "text", value: name, placeholder: "name", oninput: changed });
      const inner = fieldsOf(field.fields, v);
      const card = h("details", { class: "item" },
        h("summary", {}, h("span", { class: "item-title" }, name || "(new)"),
          h("span", { class: "item-tools" }, h("button", { type: "button", class: "small danger", text: "remove", onclick: (e) => { e.preventDefault(); card.remove(); changed(); } }))),
        h("label", { class: "field" }, h("span", { class: "field-label", text: "Name" }), nameIn), inner.el);
      if (open) card.open = true;
      card._get = () => [nameIn.value.trim(), inner.get()];
      items.append(card);
    }
    for (const [k, v] of Object.entries(isObj(value) ? value : {})) item(k, v, false);
    const add = h("button", { type: "button", class: "small", text: "+ add", onclick: () => { item("", {}, true); changed(); } });
    return {
      el: label(field, h("div", {}, items, add)),
      get() {
        const out = {};
        for (const c of items.children) { const [k, v] = c._get(); if (k) out[k] = v; }
        return Object.keys(out).length ? out : undefined;
      },
    };
  }

  // A pipeline: one stage per line, "a, b" in parallel. A stage whose names did
  // not change keeps the spelling it had in the file.
  function stageNames(stage) {
    if (typeof stage === "string") return [stage];
    if (isObj(stage) && "skill" in stage) return [String(stage.skill)];
    if (isObj(stage) && Array.isArray(stage.parallel)) return stage.parallel.map(String);
    return [];
  }

  function stagesEditor(field, value) {
    const original = Array.isArray(value) ? value : [];
    const ta = h("textarea", { rows: Math.max(2, original.length + 1), class: "code", spellcheck: "false", oninput: changed });
    ta.value = original.map((s) => stageNames(s).join(", ")).join("\n");
    return {
      el: label(field, ta),
      get() {
        const stages = ta.value.split("\n").map((l) => l.split(",").map((s) => s.trim()).filter(Boolean)).filter((s) => s.length);
        if (!stages.length) return undefined;
        return stages.map((names, i) => {
          if (original[i] !== undefined && same(stageNames(original[i]), names)) return original[i];
          return names.length === 1 ? { skill: names[0] } : { parallel: names };
        });
      },
    };
  }

  // ------------------------------------------------------------------ the page

  const forms = document.getElementById("settings-forms");
  const nav = document.getElementById("settings-nav");
  const blocks = []; // {section, get, initial}

  for (const section of data.sections) {
    const value = data.values[section.root];
    let ed;
    if (section.type === "object") ed = objectEditor(section, value, false);
    else if (section.type === "objects") ed = listEditor({ ...section, key: null }, value);
    else ed = yamlBox(section, value);
    const card = h("section", { class: "card settings-section", id: "sec-" + section.id, "data-tab": section.id, hidden: true },
      h("h2", {}, section.title, h("code", { class: "root", text: section.root + ":" }),
        data.present.includes(section.root) ? null : h("span", { class: "badge muted", text: "not in the file: defaults" })),
      h("p", { class: "hint", text: section.intro }),
      ed.el,
      h("div", { class: "buttons" }, h("button", { type: "button", text: "Discard changes to " + section.title, onclick: () => location.reload() })));
    forms.append(card);
    blocks.push({ section, ed, initial: null });
  }
  for (const b of blocks) b.initial = JSON.stringify(b.ed.get() ?? null);

  const tabs = [
    ...data.sections.map((s) => [s.id, s.title]),
    ["yaml", "YAML (whole file)"], ["env", "Environment"], ["history", "History"],
  ];
  function show(id) {
    for (const sec of document.querySelectorAll(".settings-section")) sec.hidden = sec.dataset.tab !== id;
    for (const a of nav.querySelectorAll("a")) a.classList.toggle("active", a.dataset.tab === id);
    history.replaceState(null, "", "#" + id);
  }
  for (const [id, title] of tabs) {
    nav.append(h("a", { href: "#" + id, "data-tab": id, text: title, onclick: (e) => { e.preventDefault(); show(id); } }));
  }

  const yamlText = document.getElementById("yaml-text");
  yamlText.value = data.text;
  let digest = data.digest;

  const bar = document.getElementById("save-bar");
  const dirtyList = document.getElementById("dirty-list");
  function dirty() {
    return blocks.filter((b) => JSON.stringify(b.ed.get() ?? null) !== b.initial);
  }
  onChange = () => {
    const d = dirty();
    for (const a of nav.querySelectorAll("a")) a.classList.toggle("dirty", d.some((b) => b.section.id === a.dataset.tab));
    bar.hidden = !d.length;
    dirtyList.textContent = d.length ? "Changed: " + d.map((b) => b.section.title).join(", ") : "";
  };

  // ------------------------------------------------------------------ talking to the server

  const flash = document.getElementById("flash");
  function say(kind, title, problems, diff) {
    flash.hidden = false;
    flash.className = "flash " + kind;
    flash.replaceChildren(...[
      h("b", { text: title }),
      problems && problems.length ? h("ul", {}, problems.map((p) => h("li", {}, h("pre", { class: "problem", text: p })))) : null,
      diff ? h("details", { open: true }, h("summary", { text: "What changes in config.yaml" }), h("pre", { class: "diff", text: diff })) : null,
    ].filter(Boolean));
    flash.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  async function post(url, body) {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      body: JSON.stringify(body),
    });
    let out = {};
    try { out = await res.json(); } catch (e) { out = { error: res.status + " " + res.statusText }; }
    return [res.ok, out];
  }

  function changes() {
    const out = {};
    for (const b of dirty()) out[b.section.root] = b.ed.get() ?? null;
    return out;
  }

  async function check(body) {
    const [ok, out] = await post("/settings/check", body);
    if (ok) say("ok", out.diff ? "radar would load this. Not saved yet." : "Nothing would change.", null, out.diff);
    else say("bad", "radar would not load this — nothing is saved", out.problems || [out.error]);
  }

  async function save(body) {
    const [ok, out] = await post("/settings", { ...body, digest });
    if (!ok) {
      say("bad", out.conflict ? "Not saved: the file changed" : "Not saved", out.problems || [out.error]);
      return;
    }
    sessionStorage.setItem("radar-settings-saved", JSON.stringify({ diff: out.diff, pending: out.pending }));
    location.reload();
  }

  document.getElementById("check").addEventListener("click", () => check({ changes: changes() }));
  document.getElementById("save").addEventListener("click", () => save({ changes: changes() }));
  document.getElementById("discard").addEventListener("click", () => location.reload());
  document.getElementById("yaml-check").addEventListener("click", () => check({ text: yamlText.value }));
  document.getElementById("yaml-save").addEventListener("click", () => save({ text: yamlText.value }));

  const restart = document.getElementById("restart");
  if (restart) {
    restart.addEventListener("click", async () => {
      restart.disabled = true;
      const [ok, out] = await post("/settings/restart", {});
      if (!ok) { restart.disabled = false; say("bad", out.error || "Not restarted", out.problems); return; }
      say("ok", "Restarting… the page reloads when radar is back.");
      const started = Date.now();
      await new Promise((r) => setTimeout(r, 1500));
      for (;;) {
        try {
          const res = await fetch("/healthz", { cache: "no-store" });
          if (res.ok) { location.reload(); return; }
        } catch (e) { /* still down */ }
        if (Date.now() - started > 90000) { say("bad", "radar did not come back within 90s: look at its log on the server."); return; }
        await new Promise((r) => setTimeout(r, 1000));
      }
    });
  }

  const saved = sessionStorage.getItem("radar-settings-saved");
  if (saved) {
    sessionStorage.removeItem("radar-settings-saved");
    const s = JSON.parse(saved);
    say("ok", "Saved." + (s.pending ? " Restart radar to apply it." : ""), null, s.diff);
  }

  const first = (location.hash || "").slice(1);
  show(tabs.some(([id]) => id === first) ? first : tabs[0][0]);
})();
