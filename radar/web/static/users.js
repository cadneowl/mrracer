// The admin's Users page: add, reset, disable, make admin, edit names and e-mails, merge.
(function () {
  "use strict";
  const csrf = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
  const flash = document.getElementById("users-flash");

  function say(kind, text, secret) {
    flash.hidden = false;
    flash.className = "flash " + kind;
    flash.textContent = text;
    if (secret) {
      const code = document.createElement("code");
      code.className = "secret";
      code.textContent = secret;
      flash.append(" ", code, " — shown once: copy it now and hand it over. They choose their own at first sign-in.");
    }
  }

  async function post(url, body) {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      body: JSON.stringify(body || {}),
    });
    let out = {};
    try { out = await res.json(); } catch (e) { out = { error: res.status + " " + res.statusText }; }
    if (!res.ok) throw new Error(out.error || "refused");
    return out;
  }

  const path = (name, what) => "/admin/users/" + encodeURIComponent(name) + "/" + what;

  document.querySelectorAll("tr[data-name]").forEach((row) => {
    const name = row.dataset.name;
    const on = (sel, fn) => { const el = row.querySelector(sel); if (el) el.addEventListener("click", fn); };
    on('[data-act="save"]', async () => {
      try {
        await post(path(name, "profile"), {
          display_name: row.querySelector('[data-field="display"]').value,
          gitlab_username: row.querySelector('[data-field="gitlab"]').value,
          email: row.querySelector('[data-field="email"]').value,
        });
        const admin = row.querySelector('[data-field="admin"]');
        if (!admin.disabled) await post(path(name, "admin"), { admin: admin.checked });
        say("ok", name + " saved.");
      } catch (e) { say("bad", e.message); }
    });
    on('[data-act="reset"]', async () => {
      try {
        const out = await post(path(name, "reset"));
        say("ok", "New temporary password for " + name + ":", out.password);
      } catch (e) { say("bad", e.message); }
    });
    on('[data-act="disable"]', async () => {
      const disabling = !row.classList.contains("disabled");
      try {
        await post(path(name, "disabled"), { disabled: disabling });
        location.reload();
      } catch (e) { say("bad", e.message); }
    });
    const into = row.querySelector('[data-field="into"]');
    if (into) into.addEventListener("change", async () => {
      const target = into.value;
      if (!target) return;
      // an in-page confirmation, not window.confirm: the button must be pressed a second time
      say("bad", "Merge " + name + " into " + target + "? " + target + " keeps its name, role and history and takes over "
        + name + "'s sign-in; " + name + " is removed. ");
      const go = document.createElement("button");
      go.textContent = "Merge";
      go.addEventListener("click", async () => {
        try {
          await post(path(name, "merge"), { into: target });
          location.reload();
        } catch (e) { say("bad", e.message); }
      });
      const no = document.createElement("button");
      no.textContent = "Cancel";
      no.addEventListener("click", () => { into.value = ""; flash.hidden = true; });
      flash.append(go, " ", no);
    });
  });

  const form = document.getElementById("add-user");
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = new FormData(form);
    try {
      const out = await post("/admin/users", {
        name: f.get("name"),
        display_name: f.get("display_name"),
        gitlab_username: f.get("gitlab_username"),
        email: f.get("email"),
        admin: f.get("admin") === "on",
      });
      form.reset();
      say("ok", "Added " + out.user.name + ". Temporary password:", out.password);
      // the table gains the row on the next load; the password is not shown again
    } catch (err) { say("bad", err.message); }
  });
})();
