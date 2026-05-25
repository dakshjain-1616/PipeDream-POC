// Pipedream Connect Chat — single-user POC

const $ = (sel) => document.querySelector(sel);
const el = (tag, attrs = {}, ...children) => {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k === "html") node.innerHTML = v;
    else if (k.startsWith("on") && typeof v === "function")
      node.addEventListener(k.slice(2).toLowerCase(), v);
    else node.setAttribute(k, v);
  }
  for (const c of children) {
    if (c == null) continue;
    node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
  }
  return node;
};
const escape = (s) =>
  String(s ?? "").replace(/[&<>"]/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;",
  }[c]));
const truncate = (s, n) => (s && s.length > n ? s.slice(0, n) + "…" : s);

const state = { connected: false };

// ─── health + connections poll ──────────────────────────────

async function probeHealth() {
  try {
    const r = await fetch("/api/health").then((r) => r.json());
    setDot("pipedream", r.has_pipedream_client, r.has_pipedream_client ? "ready" : "no key");
    setDot("llm", r.has_openrouter_key, r.has_openrouter_key ? "ready" : "no key");
  } catch {
    setDot("pipedream", false, "down");
    setDot("llm", false, "down");
  }
}
function setDot(which, ok, label) {
  const dot = $(`#dot-${which}`);
  const lbl = $(`#lbl-${which}`);
  if (!dot || !lbl) return;
  dot.classList.toggle("ok", !!ok);
  dot.classList.toggle("bad", !ok);
  lbl.textContent = label;
}

async function refreshConnections({ sync = false } = {}) {
  try {
    const r = await fetch(`/api/connections${sync ? "?sync=true" : ""}`).then((r) => r.json());
    renderIntegrations(Array.isArray(r.connected) ? r.connected : []);
    renderLog(Array.isArray(r.log) ? r.log : []);
    await refreshCapabilities({ sync });
    state.connected = (r.connected || []).some((c) => c.connected);
  } catch (e) {
    renderIntegrations([]);
    renderLog([{ ts: new Date().toISOString(), level: "error", message: `connections error: ${String(e)}` }]);
  }
  const send = $("#send");
  const prompt = $("#prompt");
  if (send && prompt) send.disabled = prompt.value.trim() === "";
}

function renderIntegrations(list) {
  const box = $("#integrations");
  box.innerHTML = "";
  for (const item of list) {
    const acc = item.accounts[0];
    const iconLetter = item.provider[0].toUpperCase();
    const node = el(
      "div",
      { class: "integration" + (item.connected ? " connected" : "") },
      el("div", { class: "icon" }, iconLetter),
      el(
        "div",
        {},
        el("div", { class: "pname" }, item.provider.replace("-", " ")),
        el(
          "div",
          { class: "pmeta" },
          item.connected ? truncate(acc?.account_id || "", 18) : "not connected"
        )
      ),
      item.connected
        ? el("button", { class: "act-btn danger", onClick: () => disconnect(item.provider) }, "✕")
        : el("button", { class: "act-btn", onClick: () => connect(item.provider) }, "connect")
    );
    box.appendChild(node);
  }
}

function renderLog(entries) {
  const box = $("#log");
  box.innerHTML = "";
  for (const e of entries.slice(-30)) {
    box.appendChild(
      el(
        "div",
        { class: "log-row", "data-level": e.level },
        el("span", { class: "lts" }, e.ts.slice(11, 19)),
        document.createTextNode(e.message)
      )
    );
  }
  box.scrollTop = box.scrollHeight;
}



async function refreshCapabilities({ sync = true } = {}) {
  try {
    const r = await fetch(`/api/capabilities${sync ? "?sync=true" : ""}`).then((x) => x.json());
    renderCapabilities(r.providers || []);
  } catch (e) {
    renderCapabilities([{ provider: "unknown", read_ok: false, write_ok: false, notes: ["capability probe unavailable"] }]);
  }
}

function renderCapabilities(items) {
  const box = $("#capabilities");
  if (!box) return;
  box.innerHTML = "";
  for (const it of items) {
    const row = el("div", { class: "log-row" },
      el("span", { class: "lts" }, (it.provider || "unknown").slice(0, 8)),
      document.createTextNode(`read:${it.read_ok ? "ok" : "no"} write:${it.write_ok ? "ok" : "no"}`)
    );
    box.appendChild(row);
    const note = (it.notes || [])[0];
    if (note) box.appendChild(el("div", { class: "log-row", "data-level": it.write_ok ? "info" : "warn" }, el("span", { class: "lts" }, "note"), document.createTextNode(note.slice(0, 120))));
  }
  box.scrollTop = box.scrollHeight;
}

// ─── connect/disconnect ─────────────────────────────────────

async function connect(provider) {
  const r = await fetch("/api/connect", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ provider }),
  });
  if (!r.ok) {
    const body = await r.text();
    if (body.includes("does not have any default auth config")) {
      showAuthConfigHelp(provider);
    } else {
      alert("Failed to start connection: " + body);
    }
    return;
  }
  const data = await r.json();
  showModal(provider, data.auth_link_url);
  // start aggressive polling so the connection auto-appears once OAuth finishes
  pollConnectionsUntilNew(provider);
}

function showAuthConfigHelp(provider) {
  $("#modal-title").textContent = `Set up ${provider} in Pipedream first`;
  $("#link-url").innerHTML = `
    Your Pipedream project is not ready for <b>${escape(provider)}</b> yet,
    so we can't generate an OAuth link.
    <br><br>
    <b>To fix (one-time, ~2 min):</b><br>
    1. Open <a href="https://pipedream.com" target="_blank" rel="noopener" style="color:#ef5b25">pipedream.com</a><br>
    2. Go to <b>Connect → Projects</b> and open your project<br>
    3. Ensure app auth is configured for <b>${escape(provider)}</b> in that project<br>
    4. Save, then come back here and click <b>Connect</b> again.
  `;
  $("#open-link").href = "https://pipedream.com";
  $("#open-link").textContent = "Open Pipedream dashboard ↗";
  $("#copy-link").style.display = "none";
  $("#modal").style.display = "flex";
}

async function disconnect(provider) {
  if (!confirm(`Disconnect ${provider} locally? (won't revoke OAuth on Pipedream)`)) return;
  await fetch(`/api/connections/${provider}`, { method: "DELETE" });
  refreshConnections();
}

async function pollConnectionsUntilNew(provider) {
  // poll every 2s for up to 2 minutes, until this provider is connected
  const deadline = Date.now() + 120_000;
  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 2000));
    await refreshConnections({ sync: true });
    const inputs = document.querySelectorAll(`.integration.connected .pname`);
    if ([...inputs].some((n) => n.textContent.replace(" ", "-") === provider)) {
      // hide modal — connection arrived
      $("#modal").style.display = "none";
      return;
    }
  }
}

function showModal(provider, url) {
  $("#modal-title").textContent = `Connect ${provider.replace("-", " ")}`;
  $("#link-url").textContent = url || "(empty url)";
  $("#open-link").href = url || "#";
  $("#open-link").textContent = "Open authorise page ↗";
  $("#copy-link").style.display = "";
  $("#modal").style.display = "flex";
}
$("#close-modal").addEventListener("click", () => ($("#modal").style.display = "none"));
$("#copy-link").addEventListener("click", () => {
  navigator.clipboard.writeText($("#link-url").textContent);
  $("#copy-link").textContent = "copied!";
  setTimeout(() => ($("#copy-link").textContent = "Copy link"), 1200);
});

// ─── composer ───────────────────────────────────────────────

const promptEl = $("#prompt");
const sendBtn = $("#send");

promptEl.addEventListener("input", () => {
  promptEl.style.height = "auto";
  promptEl.style.height = Math.min(promptEl.scrollHeight, 180) + "px";
  sendBtn.disabled = promptEl.value.trim() === "";
});
promptEl.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    if (!sendBtn.disabled) $("#composer").requestSubmit();
  }
});

$("#composer").addEventListener("submit", async (e) => {
  e.preventDefault();
  const text = promptEl.value.trim();
  if (!text) return;
  promptEl.value = "";
  promptEl.style.height = "auto";
  sendBtn.disabled = true;

  pushUserMsg(text);
  const asst = pushAssistantShell();

  const r = await fetch("/api/chat", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ prompt: text }),
  });
  if (!r.ok) {
    appendEvent(asst, "error", { message: await r.text() });
    sendBtn.disabled = false;
    return;
  }
  const reader = r.body.getReader();
  const dec = new TextDecoder();
  let buf = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    const parts = buf.split("\n\n");
    buf = parts.pop();
    for (const part of parts) {
      const line = part.split("\n").find((l) => l.startsWith("data: "));
      if (!line) continue;
      try {
        const ev = JSON.parse(line.slice(6));
        if (ev.type === "answer") {
          setAnswer(
            asst,
            ev.content || "(model returned no content — see warnings above)"
          );
        } else if (ev.type === "done") {
          break;
        } else {
          appendEvent(asst, ev.type, ev);
        }
      } catch {}
    }
  }
  sendBtn.disabled = false;
});

// ─── message rendering ──────────────────────────────────────

function killEmptyState() {
  const e = document.querySelector(".empty-state");
  if (e) e.remove();
}

function pushUserMsg(text) {
  killEmptyState();
  const node = el(
    "div",
    { class: "msg user" },
    el("div", { class: "avatar" }, "Y"),
    el(
      "div",
      {},
      el("div", { class: "who" }, "you"),
      el("div", { class: "body" }, text)
    )
  );
  $("#messages").appendChild(node);
  scrollToBottom();
}

function pushAssistantShell() {
  killEmptyState();
  const events = el("div", { class: "events" });
  const body = el("div", { class: "body" });
  const node = el(
    "div",
    { class: "msg assistant" },
    el("div", { class: "avatar" }, "S"),
    el(
      "div",
      {},
      el("div", { class: "who" }, "assistant"),
      events,
      body
    )
  );
  $("#messages").appendChild(node);
  scrollToBottom();
  return { events, body };
}

function appendEvent({ events }, kind, ev) {
  const labels = {
    loading_tools: "loading tools",
    tools_loaded: `${ev.count} tools available`,
    thinking: `thinking · turn ${ev.turn}`,
    tool_call: `calling ${ev.name}`,
    tool_result: `← ${ev.name} returned${ev.truncated ? " (truncated)" : ""}`,
    tool_error: `✗ ${ev.name} failed`,
    warning: "warning",
    error: "error",
  };
  const label = labels[kind];
  if (!label) return;

  const parts = [el("span", { class: "ev-mark" })];
  const content = el("div", {});
  content.appendChild(el("span", { class: "ev-label" }, label));

  if (kind === "tool_call") {
    const args = el("div", { class: "ev-args" });
    for (const [k, v] of Object.entries(ev.args || {})) {
      const kv = el("span", { class: "kv" });
      kv.innerHTML = `<b>${escape(k)}</b>: ${escape(truncate(JSON.stringify(v), 80))}`;
      args.appendChild(kv);
    }
    if (!Object.keys(ev.args || {}).length)
      args.appendChild(el("span", { class: "kv" }, "no arguments"));
    content.appendChild(args);
  } else if (kind === "tool_result") {
    content.appendChild(
      el("div", { class: "ev-detail" }, truncate(ev.preview || "", 220))
    );
  } else if (kind === "tools_loaded") {
    content.appendChild(
      el("div", { class: "ev-detail" }, (ev.sample || []).slice(0, 4).join(", ") + "…")
    );
  } else if (kind === "tool_error" || kind === "warning" || kind === "error") {
    content.appendChild(el("div", { class: "ev-detail" }, ev.error || ev.message || ""));
  }

  parts.push(content);
  const evtNode = el("div", { class: "evt", "data-kind": kind }, ...parts);
  events.appendChild(evtNode);
  scrollToBottom();
}

function setAnswer({ body }, content) {
  body.innerHTML = renderMarkdown(content);
  scrollToBottom();
}

// Minimal, safe markdown→HTML for assistant output. Escapes first, then
// applies a small subset of CommonMark: fenced/inline code, headers, bold,
// italic, links, autolinks, lists, blockquotes, hr, paragraphs.
function renderMarkdown(src) {
  if (!src) return "";
  const placeholders = [];
  const stash = (html) => {
    placeholders.push(html);
    return `PH${placeholders.length - 1}`;
  };

  let s = String(src);

  // 1. Fenced code blocks ```lang\n...```  (stash before escaping)
  s = s.replace(/```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
    const cls = lang ? ` class="lang-${escape(lang)}"` : "";
    return stash(`<pre><code${cls}>${escape(code.replace(/\n$/, ""))}</code></pre>`);
  });

  // 2. Inline code `...`
  s = s.replace(/`([^`\n]+)`/g, (_, code) => stash(`<code>${escape(code)}</code>`));

  // 3. Escape remaining HTML
  s = escape(s);

  // 4. Block-level transforms — process line-by-line into block nodes.
  const lines = s.split("\n");
  const blocks = [];
  let buf = []; // accumulating paragraph lines
  let list = null; // {type: 'ul'|'ol', items: [string[]]}

  const flushPara = () => {
    if (buf.length) {
      blocks.push(`<p>${buf.join("<br>")}</p>`);
      buf = [];
    }
  };
  const flushList = () => {
    if (list) {
      const items = list.items
        .map((lns) => `<li>${lns.join("<br>")}</li>`)
        .join("");
      blocks.push(`<${list.type}>${items}</${list.type}>`);
      list = null;
    }
  };
  const flushAll = () => { flushPara(); flushList(); };

  for (const raw of lines) {
    const line = raw;
    if (!line.trim()) { flushAll(); continue; }

    // Horizontal rule
    if (/^\s*(\*\s*){3,}\s*$|^\s*-{3,}\s*$|^\s*_{3,}\s*$/.test(line)) {
      flushAll();
      blocks.push("<hr>");
      continue;
    }

    // Headers
    const h = /^(#{1,6})\s+(.*)$/.exec(line);
    if (h) {
      flushAll();
      const lvl = h[1].length;
      blocks.push(`<h${lvl}>${h[2]}</h${lvl}>`);
      continue;
    }

    // Blockquote
    const bq = /^&gt;\s?(.*)$/.exec(line);
    if (bq) {
      flushList();
      buf.push(`<blockquote>${bq[1]}</blockquote>`);
      continue;
    }

    // Unordered list
    const ul = /^\s*[-*+]\s+(.*)$/.exec(line);
    if (ul) {
      flushPara();
      if (!list || list.type !== "ul") { flushList(); list = { type: "ul", items: [] }; }
      list.items.push([ul[1]]);
      continue;
    }

    // Ordered list
    const ol = /^\s*\d+\.\s+(.*)$/.exec(line);
    if (ol) {
      flushPara();
      if (!list || list.type !== "ol") { flushList(); list = { type: "ol", items: [] }; }
      list.items.push([ol[1]]);
      continue;
    }

    // Continuation of current list item (indented)
    if (list && /^\s{2,}\S/.test(line)) {
      list.items[list.items.length - 1].push(line.trim());
      continue;
    }

    // Default: paragraph line
    flushList();
    buf.push(line);
  }
  flushAll();
  let html = blocks.join("\n");

  // 5. Inline transforms over the assembled block HTML.
  // Links [text](url) — url must be http(s) or relative path to avoid javascript:
  html = html.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+|\/[^\s)]*)\)/g,
    (_, text, url) => `<a href="${url}" target="_blank" rel="noopener noreferrer">${text}</a>`);

  // Autolink bare URLs (don't re-wrap ones already inside an <a> tag)
  html = html.replace(/(^|[^"=>])(https?:\/\/[^\s<]+)/g,
    (_, pre, url) => `${pre}<a href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>`);

  // Bold **x** / __x__
  html = html.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  html = html.replace(/(^|\W)__([^_]+)__/g, "$1<strong>$2</strong>");

  // Italic *x* / _x_  (after bold so ** isn't eaten)
  html = html.replace(/(^|[^*])\*([^*\s][^*]*)\*/g, "$1<em>$2</em>");
  html = html.replace(/(^|\W)_([^_\s][^_]*)_/g, "$1<em>$2</em>");

  // 6. Restore stashed code blocks / inline code
  html = html.replace(/PH(\d+)/g, (_, n) => placeholders[Number(n)]);

  return html;
}

function scrollToBottom() {
  const m = $("#messages");
  m.scrollTop = m.scrollHeight;
}

// ─── boot ───────────────────────────────────────────────────

$("#resync-btn").addEventListener("click", async () => {
  await refreshConnections({ sync: true });
});

(async function boot() {
  try {
    await probeHealth();
    await refreshConnections({ sync: true });
  } catch (e) {
    console.error("boot failed", e);
  }
  setInterval(async () => {
    try {
      await probeHealth();
      await refreshConnections({ sync: false });
    } catch (e) {
      console.error("poll failed", e);
    }
  }, 10000);
})();
