/* Seller support chat widget (Phase 10).
 *
 * Add to any page:
 *   <script src="https://YOUR-SERVER/widget/widget.js" data-seller="desi-threads"
 *           data-title="Desi Threads help" data-color="#8a3b12" defer></script>
 *
 * Everything lives in a shadow DOM, so the shop's CSS can't break it (and it can't break
 * the shop). The chat continues after a reload: a random session ID is kept in
 * localStorage. Replies stream word by word; return photos can be attached.
 */
(function () {
  const script = document.currentScript;
  if (!script) return;
  const seller = script.dataset.seller;
  const api = new URL(script.src).origin + "/widget";
  const title = (script.dataset.title || "Chat with us").replace(/[<>&"]/g, "");
  const color = script.dataset.color || "#1f6f5c";
  const storeKey = "sa_session_" + seller;
  let session = localStorage.getItem(storeKey);
  if (!session) {
    session = (crypto.randomUUID ? crypto.randomUUID() : String(Math.random()).slice(2) + Date.now())
      .replace(/[^A-Za-z0-9_-]/g, "");
    localStorage.setItem(storeKey, session);
  }

  const host = document.createElement("div");
  document.body.appendChild(host);
  const root = host.attachShadow({ mode: "open" });
  root.innerHTML = `
  <style>
    :host { all: initial; }
    * { box-sizing: border-box; font-family: system-ui, -apple-system, "Segoe UI", sans-serif; }
    .bubble { position: fixed; right: 20px; bottom: 20px; width: 56px; height: 56px; border-radius: 50%;
      background: ${color}; color: #fff; border: 0; cursor: pointer; font-size: 24px;
      box-shadow: 0 6px 18px rgba(0,0,0,.25); z-index: 2147483646; }
    .panel { position: fixed; right: 20px; bottom: 88px; width: min(370px, calc(100vw - 40px));
      height: min(560px, calc(100vh - 120px)); background: #fff; border-radius: 14px; display: none;
      flex-direction: column; overflow: hidden; box-shadow: 0 12px 40px rgba(0,0,0,.25); z-index: 2147483647; }
    .panel.open { display: flex; }
    header { background: ${color}; color: #fff; padding: 14px 16px; font-weight: 600; display: flex;
      justify-content: space-between; align-items: center; }
    header button { background: none; border: 0; color: #fff; font-size: 20px; cursor: pointer; }
    .log { flex: 1; overflow-y: auto; padding: 12px; background: #f6f6f4; }
    .msg { max-width: 85%; padding: 8px 11px; border-radius: 12px; margin: 6px 0; font-size: 14px;
      line-height: 1.4; white-space: pre-wrap; word-wrap: break-word; }
    .user { background: ${color}; color: #fff; margin-left: auto; border-bottom-right-radius: 3px; }
    .assistant, .agent { background: #fff; color: #222; border: 1px solid #e4e4e0; border-bottom-left-radius: 3px; }
    .agent::before { content: "Support team"; display: block; font-size: 11px; color: #777; margin-bottom: 2px; }
    .update { background: #fff7e0; color: #5a4300; border: 1px solid #f0dd9c; font-size: 13px; margin: 8px auto; }
    .status { font-size: 12px; color: #777; margin: 4px 2px; }
    form { display: flex; gap: 6px; padding: 10px; border-top: 1px solid #eee; background: #fff; }
    input[type=text] { flex: 1; border: 1px solid #ccc; border-radius: 18px; padding: 9px 13px; font-size: 14px; }
    .icon { background: none; border: 0; font-size: 20px; cursor: pointer; padding: 0 4px; }
    .send { background: ${color}; color: #fff; border: 0; border-radius: 18px; padding: 0 14px; cursor: pointer; }
    .send:disabled { opacity: .5; }
  </style>
  <button class="bubble" aria-label="Open chat">💬</button>
  <div class="panel" role="dialog" aria-label="${title}">
    <header><span>${title}</span><button class="close" aria-label="Close">×</button></header>
    <div class="log" aria-live="polite"></div>
    <form>
      <button type="button" class="icon photo" title="Attach a photo" aria-label="Attach a photo">📎</button>
      <input type="file" accept="image/*" hidden>
      <input type="text" placeholder="Type a message…" maxlength="2000" aria-label="Message">
      <button class="send" type="submit">Send</button>
    </form>
  </div>`;

  const $ = (s) => root.querySelector(s);
  const log = $(".log"), panel = $(".panel"), input = $("input[type=text]"), send = $(".send");
  const seen = new Set();
  let busy = false, poller = null;

  function add(role, text, id) {
    if (id && seen.has(id)) return null;
    if (id) seen.add(id);
    const el = document.createElement("div");
    el.className = "msg " + role;
    el.textContent = text;
    log.appendChild(el);
    log.scrollTop = log.scrollHeight;
    return el;
  }

  // markOnly: after a live reply, just remember the IDs of what is already on screen.
  async function loadHistory(markOnly = false) {
    try {
      const r = await fetch(`${api}/${seller}/history?session=${session}`);
      if (!r.ok) return;
      const data = await r.json();
      if (markOnly) { data.messages.forEach((m) => seen.add(m.id)); return; }
      if (!busy) for (const m of data.messages) add(m.role, m.text, m.id);
    } catch (e) { /* offline: try again later */ }
  }

  async function ask(text) {
    busy = true; send.disabled = true;
    add("user", text);
    const status = document.createElement("div");
    status.className = "status"; status.textContent = "Typing…";
    log.appendChild(status);
    let bubble = null, reply = "";
    try {
      const r = await fetch(`${api}/${seller}/chat`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session, message: text }),
      });
      if (!r.ok) throw new Error((await r.json()).detail || r.statusText);
      const reader = r.body.getReader(), dec = new TextDecoder();
      let buf = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let cut;
        while ((cut = buf.indexOf("\n\n")) >= 0) {
          const block = buf.slice(0, cut); buf = buf.slice(cut + 2);
          const line = block.split("\n").find((l) => l.startsWith("data: "));
          if (!line) continue;
          const ev = JSON.parse(line.slice(6));
          if (ev.type === "status") status.textContent = ev.text;
          if (ev.type === "delta") {
            reply += ev.text;
            bubble = bubble || add("assistant", "");
            bubble.textContent = reply;
            log.scrollTop = log.scrollHeight;
          }
          if (ev.type === "replace") { reply = ""; if (bubble) bubble.textContent = ""; }
          if (ev.type === "done") {
            if (ev.reply && (!bubble || reply !== ev.reply)) {
              bubble = bubble || add("assistant", "");
              bubble.textContent = ev.reply;
            }
            if (ev.with_human && !ev.reply) add("status", "Our support team will reply here.");
          }
          if (ev.type === "error") add("status", ev.detail);
        }
      }
    } catch (e) {
      add("status", "Sorry, the message didn't go through. Please try again.");
    } finally {
      status.remove(); busy = false; send.disabled = false; input.focus();
      await loadHistory(true);  // what we just showed live is now "seen"
    }
  }

  $("form").addEventListener("submit", (e) => {
    e.preventDefault();
    const text = input.value.trim();
    if (!text || busy) return;
    input.value = "";
    ask(text);
  });
  $(".photo").addEventListener("click", () => $("input[type=file]").click());
  $("input[type=file]").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    if (!file) return;
    const form = new FormData(); form.append("file", file);
    const r = await fetch(`${api}/${seller}/photos?session=${session}`, { method: "POST", body: form });
    const data = await r.json();
    add("status", r.ok ? `Photo attached (${data.photos} so far).` : data.detail);
    e.target.value = "";
  });
  $(".bubble").addEventListener("click", () => {
    panel.classList.toggle("open");
    if (panel.classList.contains("open")) {
      input.focus();
      if (!log.childElementCount) { add("assistant", "Hi! How can I help you today?"); loadHistory(); }
      poller = poller || setInterval(() => { if (!busy) loadHistory(); }, 8000);
    }
  });
  $(".close").addEventListener("click", () => panel.classList.remove("open"));
})();
