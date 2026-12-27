"use strict";

/* ── основа ─────────────────────────────────────────────────────────────── */

// Весь текст попадает в DOM через textContent: данные площадок не исполняются как HTML.
function h(tag, props, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (key === "class") el.className = value;
    else if (key === "value" || key === "checked") el[key] = value;
    else el.setAttribute(key, value === true ? "" : value);
  }
  el.append(...children.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false));
  return el;
}

const $root = document.getElementById("root");
let schema = null;
let state = null;
let cleanup = [];       // таймеры текущей страницы
let dirty = false;      // несохранённая форма

class ApiFail extends Error {
  constructor(message, status, fields) { super(message); this.status = status; this.fields = fields || {}; }
}

async function api(method, path, body) {
  let res;
  try {
    res = await fetch("/api/" + path, {
      method, credentials: "same-origin",
      headers: { "X-Combain": "1", ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch {
    throw new ApiFail("Программа не отвечает. Проверьте, что она запущена", 0);
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    if (res.status === 401) showGate();
    throw new ApiFail(data.error || "Ошибка " + res.status, res.status, data.fields);
  }
  return data;
}

function toast(text, bad) {
  const el = h("div", { class: bad ? "toast bad" : "toast" }, text);
  document.getElementById("toasts").append(el);
  setTimeout(() => el.remove(), bad ? 7000 : 3500);
}

// Выполнить действие с блокировкой кнопки и показом ошибки.
async function act(button, fn) {
  if (button) button.disabled = true;
  try { return await fn(); }
  catch (e) { if (e.status !== 401) toast(e.message, true); }
  finally { if (button) button.disabled = false; }
}

function confirmDialog(title, text, action, danger) {
  return new Promise((resolve) => {
    const close = (v) => { dlg.close(); dlg.remove(); resolve(v); };
    const dlg = h("dialog", { oncancel: () => close(false) },
      h("h2", {}, title), h("p", { class: "muted" }, text),
      h("div", { class: "actions" },
        h("button", { class: "btn", type: "button", onclick: () => close(false) }, "Отмена"),
        h("button", { class: danger ? "btn danger" : "btn primary", type: "button", onclick: () => close(true) }, action)));
    document.body.append(dlg);
    dlg.showModal();
  });
}

function every(ms, fn) {
  let live = true;
  const tick = async () => {
    if (!live) return;
    if (!document.hidden) await fn().catch((e) => { if (e.status === 401) live = false; });
    if (live) timer = setTimeout(tick, ms);
  };
  let timer = setTimeout(tick, ms);
  cleanup.push(() => { live = false; clearTimeout(timer); });
}

// Перерисовать блок, только если он изменился: не сбивает фокус и выделение.
function patch(host, next) {
  if (host.firstChild && host.firstChild.outerHTML === next.outerHTML) return;
  const key = document.activeElement && host.contains(document.activeElement) && document.activeElement.dataset.key;
  host.replaceChildren(next);
  if (key) host.querySelector(`[data-key="${CSS.escape(key)}"]`)?.focus();
}

/* ── форматирование ─────────────────────────────────────────────────────── */

const fmtTime = new Intl.DateTimeFormat("ru", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
const fmtDate = new Intl.DateTimeFormat("ru", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
const time = (ts) => fmtTime.format(new Date(ts * 1000));
const date = (ts) => fmtDate.format(new Date(ts * 1000));

function ago(ts) {
  if (!ts) return "ещё не было";
  const s = Math.max(0, state.now - ts);
  if (s < 60) return "меньше минуты назад";
  if (s < 3600) return Math.floor(s / 60) + " мин назад";
  if (s < 86400) return Math.floor(s / 3600) + " ч назад";
  return date(ts);
}

const STATUS = {
  running: ["ok", "Работает"], starting: ["", "Запускается"], stopping: ["", "Останавливается"],
  degraded: ["warn", "Есть сбои"], error: ["bad", "Ошибка"], paused: ["off", "Остановлен"], off: ["off", "Выключен"],
};
const DEAL = {
  new: ["", "Новая"], sent: ["warn", "Ждёт подтверждения"], confirmed: ["", "Ждёт покупателя"],
  accepted: ["ok", "Завершена"], error: ["bad", "Ошибка"], failed: ["bad", "Не состоялась"],
};
const badge = (map, key) => h("span", { class: "st " + map[key][0] }, map[key][1]);
const marketTitle = (id) => schema.markets.find((m) => m.id === id)?.title || id;

function serviceStatus(account, market) {
  if (!account.markets[market].enabled) return "off";
  if (account.paused) return "paused";
  return account.runtime.services[market]?.status || "starting";
}
function steamStatus(account) {
  const s = account.runtime.steam.status;
  return s === "off" ? (account.paused ? "paused" : "off") : s;
}

/* ── вход ───────────────────────────────────────────────────────────────── */

const LINUX_UNLOCK_HINT = "Ключ будет храниться на диске этого компьютера: администратор (root) сможет расшифровать данные. Без этого боты ждут входа в панель после каждой перезагрузки";

function brand() {
  return h("div", { class: "brand" }, h("img", { src: "/icon.svg", alt: "" }), "Auto Sale Combain");
}

function resetPage() {
  cleanup.forEach((f) => f());
  cleanup = [];
  dirty = false;
  document.querySelectorAll(".toast.bad").forEach((t) => t.remove());
}

async function showGate() {
  resetPage();
  state = null;
  const ping = await api("GET", "ping");
  const setup = !ping.initialized;
  const err = h("div", { class: "note bad hidden", role: "alert" });
  const pass = h("input", { id: "p1", type: "password", required: true, autocomplete: setup ? "new-password" : "current-password", minlength: setup ? 8 : null });
  const again = h("input", { id: "p2", type: "password", required: true, autocomplete: "new-password" });
  const auto = h("input", { type: "checkbox", checked: ping.windows });
  // Код приходит в адресе ссылки от установщика: #code=…
  const code = ping.code_required && h("input", { id: "code", required: true, autocomplete: "off", spellcheck: "false",
    value: (location.hash.match(/^#code=([0-9a-f]+)$/) || [])[1] || "" });
  const button = h("button", { class: "btn primary", type: "submit" }, setup ? "Создать панель" : "Войти");
  const fail = (text) => { err.textContent = text; err.classList.remove("hidden"); };

  $root.replaceChildren(h("div", { class: "gate" }, h("form", {
    class: "stack",
    onsubmit: async (e) => {
      e.preventDefault();
      if (setup && pass.value !== again.value) return fail("Пароли не совпадают");
      button.disabled = true;
      try {
        await api("POST", setup ? "setup" : "login",
          { password: pass.value, ...(setup ? { autostart: auto.checked } : {}), ...(code ? { code: code.value } : {}) });
        if (code) history.replaceState(null, "", "#/");
        await start();
      } catch (ex) { fail(ex.message); pass.select(); }
      finally { button.disabled = false; }
    },
  },
    brand(),
    setup && h("div", {}, h("h1", {}, "Задайте мастер-пароль"),
      h("p", { class: "muted" }, "Он шифрует все аккаунты и нужен для входа в панель. Восстановить его нельзя, поэтому сохраните пароль в надёжном месте.")),
    err,
    code && h("div", { class: "field" }, h("label", { for: "code" }, "Код установки"), code,
      h("span", { class: "hint" }, "Установщик показал его в терминале сервера. Посмотреть снова: sudo cat /var/lib/auto-sale-combain/instance.json")),
    h("div", { class: "field" }, h("label", { for: "p1" }, "Мастер-пароль"), pass,
      setup && h("span", { class: "hint" }, "Не короче 8 символов")),
    setup && h("div", { class: "field" }, h("label", { for: "p2" }, "Повторите пароль"), again),
    setup && h("label", { class: "check" }, auto,
      h("span", {}, ping.windows ? "Запускать ботов вместе с Windows" : "Запускать ботов после перезагрузки без пароля",
        h("span", { class: "muted small" }, ping.windows
          ? "Без ввода пароля. Ключ защищён вашей учётной записью Windows" : LINUX_UNLOCK_HINT))),
    button)));
  pass.focus();
}

/* ── каркас и маршруты ──────────────────────────────────────────────────── */

const NAV = [["#/", "Обзор"], ["#/deals", "Сделки"], ["#/log", "Журнал"], ["#/settings", "Настройки"]];

async function refresh() { state = await api("GET", "state"); }

async function start() {
  schema = schema || await api("GET", "schema");
  await refresh();
  route();
}

function route() {
  if (!state) return;
  resetPage();
  const path = location.hash || "#/";
  const page = h("main", { class: "main" });
  const [, section, id, tab] = path.split("/");
  $root.replaceChildren(h("div", { class: "shell" },
    h("nav", { class: "side", "aria-label": "Разделы" }, brand(),
      NAV.map(([href, title]) => h("a", {
        href, "aria-current": (href === "#/" ? !section || section === "account" : path.startsWith(href)) ? "page" : null,
      }, title)),
      h("div", { class: "foot" }, h("span", { class: "muted small" }, "Версия " + state.version),
        h("button", { class: "btn text", type: "button", onclick: async () => { await api("POST", "logout", {}); showGate(); } }, "Выйти"))),
    page));
  const account = section === "account" && state.accounts.find((a) => a.id === id);
  if (section === "deals") dealsPage(page);
  else if (section === "log") logPage(page, id);
  else if (section === "settings") settingsPage(page);
  else if (section === "account" && id === "new") accountForm(page, null);
  else if (account) accountPage(page, account.id, tab);
  else overviewPage(page);
  window.scrollTo(0, 0);
}

let lastHash = location.hash;
window.addEventListener("hashchange", async () => {
  if (dirty && !(await confirmDialog("Уйти без сохранения?", "Изменения в форме будут потеряны.", "Уйти"))) {
    dirty = false;
    history.replaceState(null, "", lastHash || "#/");
    dirty = true;
    return;
  }
  lastHash = location.hash;
  route();
});
window.addEventListener("beforeunload", (e) => { if (dirty) e.preventDefault(); });

/* ── обзор ──────────────────────────────────────────────────────────────── */

function problems() {
  const out = [];
  for (const a of state.accounts) {
    if (a.paused) continue;
    const steamDown = a.runtime.steam.status === "error";
    if (steamDown) out.push({ a, where: "Steam", status: "error", text: a.runtime.steam.error });
    for (const m of schema.markets) {
      const s = a.runtime.services[m.id];
      if (!s || !["error", "degraded"].includes(s.status) || (steamDown && s.status === "error")) continue;
      const check = s.checks.find((c) => c.fails >= 2);
      out.push({ a, where: m.title, status: s.status, text: s.error || (check && `${check.name}: ${check.error}`), market: m.id });
    }
  }
  return out;
}

function overviewPage(page) {
  const host = h("div");
  page.append(host);
  const draw = () => patch(host, overview());
  draw();
  every(2000, async () => { await refresh(); draw(); });
}

function overview() {
  const list = state.accounts;
  const add = h("a", { class: "btn primary", href: "#/account/new" }, "Добавить аккаунт");
  if (!list.length) {
    return h("div", {}, h("div", { class: "head" }, h("div", { class: "titles" }, h("h1", {}, "Обзор"))),
      h("div", { class: "panel empty" }, h("h2", {}, "Аккаунтов пока нет"),
        h("p", { class: "muted" }, "Добавьте аккаунт Steam и включите нужные площадки. Можно загрузить .maFile или config.json из прежних ботов."), add));
  }
  const statuses = list.flatMap((a) => schema.markets.map((m) => serviceStatus(a, m.id)));
  const enabled = statuses.filter((s) => s !== "off").length;
  const working = statuses.filter((s) => s === "running").length;
  const bad = problems();
  const allPaused = list.every((a) => a.paused);
  const pauseAll = h("button", {
    class: "btn", type: "button", "data-key": "pause",
    onclick: async (e) => {
      const button = e.currentTarget;
      if (!allPaused && !(await confirmDialog("Остановить всех ботов?", "Новые продажи не будут обрабатываться, пока вы не запустите ботов снова.", "Остановить"))) return;
      act(button, async () => { await api("POST", "pause-all", { paused: !allPaused }); await refresh(); route(); });
    },
  }, allPaused ? "Запустить всех" : "Остановить всех");
  const stat = (value, label, cls) => h("div", { class: cls || "" }, h("b", { class: "num" }, value), h("span", { class: "muted" }, label));

  return h("div", {},
    h("div", { class: "head" }, h("div", { class: "titles" }, h("h1", {}, "Обзор")), pauseAll, add),
    h("section", { class: "panel stats" },
      stat(`${working} из ${enabled}`, "ботов работает"),
      stat(state.stats.waiting, "сделок в работе"),
      stat(state.stats.accepted, "завершено сегодня"),
      stat(state.stats.problems, "сделок с ошибкой сегодня", state.stats.problems ? "bad" : "")),
    bad.length > 0 && h("section", { class: "panel" }, h("header", {}, h("h2", {}, "Требует внимания")),
      bad.map((p) => h("div", { class: "alert" },
        h("span", { class: "st " + STATUS[p.status][0] }, `${p.a.name}, ${p.where}`),
        h("span", { class: "grow clamp" }, p.text || "Нет подробностей"),
        h("a", { class: "btn text", href: `#/account/${p.a.id}` }, "Открыть")))),
    h("section", { class: "panel scroll" }, h("table", {},
      h("thead", {}, h("tr", {}, ["Аккаунт", "Steam", ...schema.markets.map((m) => m.title)].map((t) => h("th", {}, t)))),
      h("tbody", {}, list.map((a) => h("tr", {},
        h("td", {}, h("a", { class: "name", href: `#/account/${a.id}`, "data-key": "a" + a.id }, a.name),
          h("div", { class: "muted small num" }, a.steam_id)),
        h("td", {}, badge(STATUS, steamStatus(a))),
        schema.markets.map((m) => h("td", {}, badge(STATUS, serviceStatus(a, m.id))))))))));
}

/* ── аккаунт ────────────────────────────────────────────────────────────── */

function accountPage(page, id, tab) {
  const editing = tab === "edit";
  const find = () => state.accounts.find((a) => a.id === id);
  const head = h("div"), host = h("div");
  page.append(head,
    h("div", { class: "tabs" },
      h("a", { href: `#/account/${id}`, "aria-current": editing ? null : "page" }, "Состояние"),
      h("a", { href: `#/account/${id}/edit`, "aria-current": editing ? "page" : null }, "Настройки"),
      h("a", { href: `#/log/${id}` }, "Журнал")), host);
  if (editing) { patch(head, accountHead(find())); accountForm(host, find()); return; }
  const draw = () => {
    const a = find();
    if (!a) { location.hash = "#/"; return; }
    patch(head, accountHead(a));
    patch(host, accountStatus(a));
  };
  draw();
  every(2000, async () => { await refresh(); draw(); });
}

const update = (id, body) => api("PUT", "accounts/" + id, body);

function accountHead(a) {
  return h("div", { class: "head" },
    h("div", { class: "titles" }, h("h1", {}, a.name), h("span", { class: "muted num" }, a.steam_id)),
    h("button", {
      class: "btn", type: "button", "data-key": "restart", disabled: a.paused,
      onclick: (e) => act(e.currentTarget, async () => { await api("POST", `accounts/${a.id}/restart`, {}); toast("Перезапускаю"); }),
    }, "Перезапустить"),
    h("button", {
      class: a.paused ? "btn primary" : "btn", type: "button", "data-key": "pause",
      onclick: (e) => act(e.currentTarget, async () => { await update(a.id, { paused: !a.paused }); await refresh(); route(); }),
    }, a.paused ? "Запустить" : "Остановить"),
    h("button", {
      class: "btn danger", type: "button", "data-key": "delete",
      onclick: async (e) => {
        const button = e.currentTarget;
        if (!(await confirmDialog(`Удалить «${a.name}»?`, "Данные аккаунта, сессии и история его сделок будут удалены безвозвратно.", "Удалить", true))) return;
        act(button, async () => { await api("DELETE", "accounts/" + a.id); await refresh(); dirty = false; location.hash = "#/"; toast("Аккаунт удалён"); });
      },
    }, "Удалить"));
}

function checksTable(checks) {
  if (!checks.length) return h("div", { class: "body muted" }, "Проверок ещё не было");
  return h("div", { class: "scroll" }, h("table", {},
    h("thead", {}, h("tr", {}, ["Проверка", "Состояние", "Последний успех", "Последняя ошибка"].map((t) => h("th", {}, t)))),
    h("tbody", {}, checks.map((c) => h("tr", {},
      h("td", {}, c.name),
      h("td", {}, h("span", { class: "st " + (c.fails >= 2 ? "bad" : c.fails ? "warn" : "ok") },
        c.fails ? `Сбоев подряд: ${c.fails}` : "В порядке")),
      h("td", { class: "nowrap" }, ago(c.last_ok)),
      h("td", { class: "clamp" }, c.error || h("span", { class: "muted" }, "нет")))))));
}

function accountStatus(a) {
  const steam = a.runtime.steam;
  return h("div", {},
    a.paused && h("div", { class: "note" }, "Аккаунт остановлен: новые продажи не обрабатываются."),
    h("section", { class: "panel" },
      h("header", {}, h("h2", { class: "grow" }, "Steam"), badge(STATUS, steamStatus(a))),
      steam.error && h("div", { class: "body" }, h("div", { class: "note bad" }, steam.error)),
      steam.status !== "off" && checksTable(steam.checks)),
    schema.markets.map((m) => {
      const s = a.runtime.services[m.id];
      const on = a.markets[m.id].enabled;
      const needsSetup = !on && m.fields.some((f) => f.required && !a.markets[m.id][f.key]);
      return h("section", { class: "panel" },
        h("header", {},
          h("div", { class: "grow" }, h("h2", {}, m.title), h("span", { class: "muted small" }, m.summary)),
          badge(STATUS, serviceStatus(a, m.id)),
          s && h("button", {
            class: "btn text", type: "button", "data-key": "r" + m.id,
            onclick: (e) => act(e.currentTarget, () => api("POST", `accounts/${a.id}/${m.id}/restart`, {})),
          }, "Перезапустить"),
          needsSetup
            ? h("a", { class: "btn", href: `#/account/${a.id}/edit` }, "Настроить")
            : h("input", {
              class: "switch", type: "checkbox", role: "switch", checked: on, "aria-label": m.title, "data-key": "s" + m.id, "data-on": String(on),
              onchange: (e) => act(e.currentTarget, async () => {
                try { await update(a.id, { markets: { [m.id]: { enabled: !on } } }); }
                finally { await refresh(); route(); }
              }),
            })),
        s?.error && h("div", { class: "body" }, h("div", { class: "note bad" }, s.error,
          s.retry_at && h("div", { class: "small" }, `Следующая попытка в ${time(s.retry_at)}`))),
        s && (s.checks.length > 0 || !s.error) && checksTable(s.checks));
    }));
}

/* ── форма аккаунта ─────────────────────────────────────────────────────── */

let uid = 0;

function fieldView(f, value, isNew) {
  const id = "f" + ++uid;
  const err = h("span", { class: "err", role: "alert" });
  let input;
  if (f.type === "bool") input = h("input", { id, type: "checkbox", checked: Boolean(value) });
  else if (f.type === "select") {
    input = h("select", { id }, f.options.map(([v, t]) => h("option", { value: v }, t)));
    input.value = value;
  } else {
    const secret = f.type === "secret" || f.type === "base64";
    input = h("input", {
      id, type: secret ? "password" : f.type === "number" ? "number" : "text",
      min: f.min, max: f.max, step: f.type === "number" ? "any" : null,
      value: secret ? "" : value ?? "", autocomplete: secret ? "new-password" : "off", spellcheck: "false",
      placeholder: secret && value ? "Сохранено. Введите, чтобы заменить" : null,
    });
  }
  const initial = f.type === "bool" ? input.checked : input.value;
  const read = () => (f.type === "bool" ? input.checked : f.type === "number" ? Number(input.value) : input.value);
  const el = f.type === "bool"
    ? h("div", { class: "field wide" }, h("label", { class: "check" }, input,
      h("span", {}, f.label, f.hint && h("span", { class: "muted small" }, f.hint))), err)
    : h("div", { class: "field" }, h("label", { for: id }, f.label + (f.required ? "" : f.type === "proxy" ? " (необязательно)" : "")),
      f.unit ? h("div", { class: "unit" }, input, h("span", { class: "muted" }, f.unit)) : input,
      f.hint && h("span", { class: "hint" }, f.hint), err);
  return {
    el, field: f,
    set(v) { if (f.type === "bool") input.checked = v; else input.value = v; },
    // Отправляются только изменённые поля: незаполненный секрет остаётся прежним.
    changed: () => isNew || (f.type === "bool" ? input.checked : input.value) !== initial,
    read,
    error(text) {
      err.textContent = text || "";
      el.classList.toggle("invalid", Boolean(text));
      if (text) { el.closest("details")?.setAttribute("open", ""); return input; }
      return null;
    },
  };
}

function fieldGroup(fields, values, isNew) {
  const views = fields.map((f) => fieldView(f, values ? values[f.key] : f.default, isNew));
  const main = views.filter((v) => !v.field.advanced), adv = views.filter((v) => v.field.advanced);
  return {
    views,
    el: h("div", { class: "stack" },
      main.length > 0 && h("div", { class: "fields" }, main.map((v) => v.el)),
      adv.length > 0 && h("details", {}, h("summary", {}, "Дополнительно"), h("div", { class: "fields" }, adv.map((v) => v.el)))),
    collect() {
      const out = {};
      for (const v of views) if (v.changed()) out[v.field.key] = v.read();
      return out;
    },
  };
}

// Имена полей в .maFile и в config.json трёх исходных ботов.
const IMPORT_KEYS = {
  steam_id: ["steam_id64", "steam_id"], login: ["steam_login", "steam_username", "account_name"],
  password: ["steam_password"], shared_secret: ["shared_secret", "steam_shared_secret"],
  identity_secret: ["identity_secret", "steam_identity_secret"], proxy: ["client_proxy", "csmoney_proxy", "steam_proxy"],
  steam_use_proxy: ["steam_use_proxy"],
};

function parseImport(text) {
  // SteamID64 не помещается в число JavaScript без потери точности — читаем как строку.
  const data = JSON.parse(text.replace(/^\uFEFF/, "").replace(/:\s*(\d{16,})/g, ':"$1"'));
  const out = { account: {}, markets: {} };
  for (const [key, names] of Object.entries(IMPORT_KEYS)) {
    const name = names.find((n) => data[n] !== undefined && data[n] !== "" && data[n] !== 0);
    if (name) out.account[key] = typeof data[name] === "boolean" ? data[name] : String(data[name]);
  }
  const session = data.Session || {};
  if (!out.account.steam_id && (session.SteamID || session.steamid)) out.account.steam_id = String(session.SteamID || session.steamid);
  if (data.csfloat_api_key) out.markets.csfloat = { api_key: data.csfloat_api_key };
  if ("csmoney_proxy" in data || "steam_username" in data) {
    out.markets.csmoney = {};
    if (data.csmoney_proxy) out.account.steam_use_proxy = true;
  }
  if ("buff_session" in data || "session_keepalive_seconds" in data) out.markets.buff = data.game ? { game: data.game } : {};
  if (!Object.keys(out.account).length && !Object.keys(out.markets).length) throw new Error("нет знакомых полей");
  return out;
}

function accountForm(page, account) {
  const isNew = !account;
  const main = fieldGroup(schema.account, account, isNew);
  const markets = schema.markets.map((m) => {
    const group = fieldGroup(m.fields, account?.markets[m.id], isNew);
    const body = h("div", { class: "body" }, group.el);
    const toggle = h("input", { class: "switch", type: "checkbox", role: "switch", "aria-label": m.title, checked: account?.markets[m.id].enabled || false });
    const sync = () => body.classList.toggle("hidden", !toggle.checked);
    toggle.addEventListener("change", sync);
    sync();
    return { id: m.id, group, toggle, sync, el: h("section", { class: "panel" },
      h("header", {}, h("div", { class: "grow" }, h("h2", {}, m.title), h("span", { class: "muted small" }, m.summary)), toggle), body) };
  });

  const fileInput = h("input", {
    type: "file", accept: ".maFile,.json", multiple: true, class: "hidden",
    onchange: async () => {
      let done = 0;
      for (const file of fileInput.files) {
        try {
          const data = parseImport(await file.text());
          for (const v of main.views) if (v.field.key in data.account) v.set(data.account[v.field.key]);
          const name = main.views.find((v) => v.field.key === "name");
          if (!name.read() && data.account.login) name.set(data.account.login);
          for (const m of markets) {
            const values = data.markets[m.id];
            if (!values) continue;
            m.toggle.checked = true;
            m.sync();
            for (const v of m.group.views) if (v.field.key in values) v.set(values[v.field.key]);
          }
          done++;
        } catch (e) {
          toast(`${file.name}: не удалось прочитать. Если maFile зашифрован, снимите шифрование в SDA`, true);
        }
      }
      if (done) { dirty = true; toast("Данные подставлены, проверьте и сохраните"); }
      fileInput.value = "";
    },
  });

  const save = h("button", { class: "btn primary", type: "submit" }, isNew ? "Добавить аккаунт" : "Сохранить");
  const form = h("form", {
    novalidate: true, autocomplete: "off",
    oninput: () => { dirty = true; },
    onsubmit: async (e) => {
      e.preventDefault();
      const views = new Map(main.views.map((v) => [v.field.key, v]));
      for (const m of markets) for (const v of m.group.views) views.set(`markets.${m.id}.${v.field.key}`, v);
      views.forEach((v) => v.error(""));
      const body = { ...main.collect(), markets: {} };
      for (const m of markets) {
        body.markets[m.id] = { enabled: m.toggle.checked, ...(m.toggle.checked ? m.group.collect() : {}) };
      }
      save.disabled = true;
      document.querySelectorAll(".toast.bad").forEach((t) => t.remove());
      try {
        const saved = isNew ? await api("POST", "accounts", body) : await update(account.id, body);
        dirty = false;
        await refresh();
        toast(isNew ? "Аккаунт добавлен" : "Сохранено");
        location.hash = `#/account/${saved.id}`;
      } catch (ex) {
        let first = null;
        for (const [key, text] of Object.entries(ex.fields || {})) {
          const input = views.get(key)?.error(text.replace(/^[^:]+: /, ""));
          first = first || input;
        }
        first?.focus();
        toast(ex.message, true);
      } finally { save.disabled = false; }
    },
  },
    h("section", { class: "panel" },
      h("header", {}, h("h2", { class: "grow" }, "Аккаунт Steam"),
        h("button", { class: "btn", type: "button", onclick: () => fileInput.click() }, "Загрузить .maFile или config.json")),
      h("div", { class: "body" }, main.el)),
    markets.map((m) => m.el),
    h("div", { class: "formbar actions" }, save,
      h("a", { class: "btn", href: isNew ? "#/" : `#/account/${account.id}`, onclick: () => { dirty = false; } }, "Отмена"),
      h("span", { class: "muted small" }, "Секреты хранятся в зашифрованном виде и обратно в панель не выводятся")));
  if (isNew) page.append(h("div", { class: "head" }, h("h1", {}, "Новый аккаунт")));
  page.append(fileInput, form);
}

/* ── сделки ─────────────────────────────────────────────────────────────── */

function accountFilter(value, onchange) {
  const el = h("select", { "aria-label": "Аккаунт", onchange }, h("option", { value: "" }, "Все аккаунты"),
    state.accounts.map((a) => h("option", { value: a.id }, a.name)));
  el.value = value || "";
  return el;
}

function dealsPage(page) {
  const size = 50;
  let offset = 0;
  const host = h("div");
  const reload = () => load().catch((e) => { if (e.status !== 401) toast(e.message, true); });
  const again = () => { offset = 0; reload(); };
  const account = accountFilter("", again);
  const market = h("select", { "aria-label": "Площадка", onchange: again }, h("option", { value: "" }, "Все площадки"),
    schema.markets.map((m) => h("option", { value: m.id }, m.title)));
  const status = h("select", { "aria-label": "Состояние", onchange: again }, h("option", { value: "" }, "Любое состояние"),
    Object.entries(DEAL).map(([k, [, t]]) => h("option", { value: k }, t)));
  let typing;
  const search = h("input", { type: "search", placeholder: "Предмет или номер", "aria-label": "Поиск",
    oninput: () => { clearTimeout(typing); typing = setTimeout(again, 300); } });

  async function load() {
    const q = new URLSearchParams({ account: account.value, market: market.value, status: status.value, search: search.value, limit: size, offset });
    const { items, total } = await api("GET", "deals?" + q);
    const names = new Map(state.accounts.map((a) => [a.id, a.name]));
    if (!total) {
      const filtered = account.value || market.value || status.value || search.value;
      patch(host, h("div", { class: "empty" }, h("h2", {}, filtered ? "Ничего не найдено" : "Сделок пока нет"),
        h("p", { class: "muted" }, filtered ? "Измените условия поиска." : "Продажи появятся здесь, как только бот их обработает.")));
      return;
    }
    patch(host, h("div", {}, h("div", { class: "scroll" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, "Дата"), h("th", {}, "Предмет"), h("th", {}, "Площадка"), h("th", {}, "Аккаунт"),
        h("th", { class: "right" }, "Цена"), h("th", {}, "Состояние"), h("th", {}, "Обмен"))),
      h("tbody", {}, items.map((d) => h("tr", {},
        h("td", { class: "nowrap num" }, date(d.created)),
        h("td", { class: "clamp" }, d.title || "Без названия", h("div", { class: "muted small num" }, d.ext_id)),
        h("td", { class: "nowrap" }, marketTitle(d.market)),
        h("td", {}, names.get(d.account_id) || ""),
        h("td", { class: "right num nowrap" }, d.price != null ? "$" + d.price.toFixed(2) : ""),
        h("td", {}, badge(DEAL, d.status), d.error && h("div", { class: "muted small clamp" }, d.error)),
        h("td", { class: "num" }, d.offer_id
          ? h("a", { href: `https://steamcommunity.com/tradeoffer/${d.offer_id}/`, target: "_blank", rel: "noreferrer noopener" }, d.offer_id) : "")))))),
      total > size && h("div", { class: "filters" },
        h("span", { class: "grow muted num" }, `${offset + 1}–${Math.min(offset + size, total)} из ${total}`),
        h("button", { class: "btn", type: "button", disabled: !offset, onclick: () => { offset -= size; reload(); } }, "Новее"),
        h("button", { class: "btn", type: "button", disabled: offset + size >= total, onclick: () => { offset += size; reload(); } }, "Старее"))));
  }
  page.append(h("div", { class: "head" }, h("h1", {}, "Сделки")),
    h("section", { class: "panel" }, h("div", { class: "filters" }, account, market, status, search), host));
  reload();
  every(5000, load);
}

/* ── журнал ─────────────────────────────────────────────────────────────── */

function logPage(page, accountId) {
  let last = 0;
  let generation = 0;
  const list = h("div", { class: "log", tabindex: "0", "aria-label": "Записи журнала" });
  const restart = () => { last = 0; generation++; list.replaceChildren(); load().catch(() => {}); };
  const account = accountFilter(accountId, restart);
  const market = h("select", { "aria-label": "Источник", onchange: restart }, h("option", { value: "" }, "Все источники"),
    ["Steam", ...schema.markets.map((m) => m.title)].map((t) => h("option", { value: t }, t)));
  const level = h("select", { "aria-label": "Важность", onchange: restart },
    [["", "Все записи"], ["WARNING", "Предупреждения и ошибки"], ["ERROR", "Только ошибки"]].map(([v, t]) => h("option", { value: v }, t)));
  let typing;
  const search = h("input", { type: "search", placeholder: "Поиск по тексту", "aria-label": "Поиск",
    oninput: () => { clearTimeout(typing); typing = setTimeout(restart, 300); } });

  async function load() {
    const mine = generation;
    const q = new URLSearchParams({ after: last, account: account.value, market: market.value, level: level.value, search: search.value });
    const { items, last_id } = await api("GET", "logs?" + q);
    if (mine !== generation) return;
    last = last_id;
    if (!items.length) {
      if (!list.children.length) list.append(h("p", { class: "empty muted" }, "Записей нет"));
      return;
    }
    list.querySelector(".empty")?.remove();
    const pinned = list.scrollHeight - list.scrollTop - list.clientHeight < 60;
    list.append(...items.map((i) => h("div", { class: i.level },
      h("span", { class: "muted", title: date(i.ts) }, time(i.ts)),
      h("span", { class: "where", title: [i.account, i.market].filter(Boolean).join(", ") }, [i.account, i.market].filter(Boolean).join(", ") || "Система"),
      h("span", { class: "msg" }, i.text))));
    while (list.children.length > 2000) list.firstChild.remove();
    if (pinned) list.scrollTop = list.scrollHeight;
  }
  page.append(h("div", { class: "head" }, h("h1", {}, "Журнал")),
    h("section", { class: "panel" }, h("div", { class: "filters" }, account, market, level, search), list));
  load().catch(() => {});
  every(2000, load);
}

/* ── настройки ──────────────────────────────────────────────────────────── */

async function settingsPage(page) {
  page.append(h("div", { class: "head" }, h("h1", {}, "Настройки")));
  const s = await act(null, () => api("GET", "settings"));
  if (!s || !page.isConnected) return;

  const toggle = (key, title, hint) => h("label", { class: "check" },
    h("input", { type: "checkbox", checked: s[key], onchange: (e) => {
      const input = e.currentTarget;
      act(input, async () => {
        try { await api("PUT", "settings", { [key]: input.checked }); toast("Сохранено"); }
        catch (ex) { input.checked = !input.checked; throw ex; }
      });
    } }), h("span", {}, title, h("span", { class: "muted small" }, hint)));

  const fields = fieldGroup([
    { key: "port", label: "Порт панели", type: "number", min: 1024, max: 65535, hint: "Применится после перезапуска программы" },
    { key: "session_hours", label: "Выход при бездействии", type: "number", min: 1, max: 720, unit: "ч" },
    { key: "log_level", label: "Подробность журнала", type: "select",
      options: [["DEBUG", "Максимальная"], ["INFO", "Обычная"], ["WARNING", "Только предупреждения и ошибки"]] },
  ], s, true);

  const submit = (fn) => async (e) => {
    e.preventDefault();
    const form = e.currentTarget;
    await act(form.querySelector("[type=submit]"), () => fn(form));
  };
  const pw = (id, label, auto) => h("div", { class: "field" }, h("label", { for: id }, label),
    h("input", { id, name: id, type: "password", required: true, autocomplete: auto, minlength: id === "cur" ? null : 8 }));

  page.append(
    h("section", { class: "panel" }, h("header", {}, h("h2", {}, "Запуск")), h("div", { class: "body stack" },
      s.windows && toggle("autostart", "Запускать программу вместе с Windows", "В фоне, без открытия браузера"),
      toggle("auto_unlock", "Запускать ботов без ввода мастер-пароля", s.windows
        ? "Ключ защищён учётной записью Windows. Для входа в панель пароль всё равно нужен" : LINUX_UNLOCK_HINT))),
    s.lan_supported && h("section", { class: "panel" }, h("header", {}, h("h2", {}, "Доступ")), h("div", { class: "body stack" },
      toggle("lan", "Открывать панель из локальной сети",
        "Только для устройств вашей сети, по HTTPS. Из интернета панель недоступна в любом случае"),
      s.lan && (s.lan_urls.length
        ? h("div", {}, h("p", {}, "Адрес для других устройств: ", s.lan_urls.map((u) => [h("b", {}, u), " "])),
          h("p", { class: "muted small clamp-wide" }, "Отпечаток сертификата SHA-256: " + s.lan_fingerprint))
        : h("p", { class: "muted" }, "Локальная сеть не найдена: у компьютера нет частного адреса. На сервере в интернете используйте SSH-туннель.")))),
    h("section", { class: "panel" }, h("header", {}, h("h2", {}, "Панель")),
      h("form", { class: "body stack", novalidate: true, onsubmit: submit(async () => {
        fields.views.forEach((v) => v.error(""));
        try { await api("PUT", "settings", fields.collect()); toast("Сохранено"); }
        catch (ex) { for (const v of fields.views) if (ex.fields[v.field.key]) v.error(ex.fields[v.field.key]); throw ex; }
      }) }, fields.el, h("div", { class: "actions" }, h("button", { class: "btn primary", type: "submit" }, "Сохранить")))),
    h("section", { class: "panel" }, h("header", {}, h("h2", {}, "Мастер-пароль")),
      h("form", { class: "body stack", onsubmit: submit(async (form) => {
        if (form.new1.value !== form.new2.value) throw new ApiFail("Новые пароли не совпадают");
        await api("POST", "password", { current: form.cur.value, new: form.new1.value });
        form.reset();
        toast("Мастер-пароль изменён");
      }) }, h("div", { class: "fields" }, pw("cur", "Текущий пароль", "current-password"), h("div"),
        pw("new1", "Новый пароль", "new-password"), pw("new2", "Повторите новый пароль", "new-password")),
        h("div", { class: "actions" }, h("button", { class: "btn", type: "submit" }, "Изменить пароль")))),
    h("section", { class: "panel" }, h("header", {}, h("h2", {}, "Данные")), h("div", { class: "body stack" },
      h("p", {}, "Аккаунты, сделки и журналы хранятся в папке ", h("b", {}, s.data_dir)),
      h("p", { class: "muted" }, "Резервная копия зашифрована: чтобы открыть её, понадобится действующий сейчас мастер-пароль."),
      h("div", { class: "actions" }, h("a", { class: "btn", href: "/api/backup", download: "" }, "Скачать резервную копию"),
        h("button", { class: "btn danger", type: "button", onclick: async (e) => {
          const button = e.currentTarget;
          if (!(await confirmDialog("Закрыть программу?", s.windows
            ? "Все боты остановятся. Чтобы запустить их снова, откройте программу с рабочего стола."
            : "Все боты остановятся. Чтобы запустить их снова, выполните: sudo systemctl start auto-sale-combain", "Закрыть", true))) return;
          act(button, async () => {
            await api("POST", "shutdown", {});
            resetPage();
            $root.replaceChildren(h("div", { class: "gate" }, h("div", { class: "empty" }, h("h1", {}, "Программа закрыта"), h("p", { class: "muted" }, "Эту вкладку можно закрыть."))));
          });
        } }, "Закрыть программу")))));
}

/* ── запуск ─────────────────────────────────────────────────────────────── */

(async () => {
  try {
    const ping = await api("GET", "ping");
    if (ping.authorized) await start(); else await showGate();
  } catch (e) {
    $root.replaceChildren(h("div", { class: "gate" }, h("div", { class: "empty" }, h("h1", {}, "Нет связи с программой"), h("p", { class: "muted" }, e.message))));
  }
})();
