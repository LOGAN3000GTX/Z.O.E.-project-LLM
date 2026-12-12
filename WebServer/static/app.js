"use strict";
 
const byId = (id) => document.getElementById(id);
const conversation = [];
let ready = false;
let busy = false;
let checking = false;
let timeoutSeconds = 120;
let activeRequest = null;
let stoppedByUser = false;
 
function updateControls() {
  byId("send").disabled = busy || checking || !ready;
  byId("new-chat").disabled = busy;
  byId("check-connection").disabled = busy || checking;
  byId("message").disabled = busy;
  byId("stop").hidden = !busy;
}
 
async function fetchJSON(url, options = {}, timeout = 8000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  try {
    const response = await fetch(url, { ...options, signal: controller.signal });
    const payload = await response.json();
    if (!response.ok) throw new Error(typeof payload.detail === "string" ? payload.detail : "The server returned an error.");
    return payload;
  } catch (error) {
    if (error.name === "AbortError") throw new Error("The request timed out. Check the Raspberry Pi and its internet connection.");
    if (error instanceof TypeError) throw new Error("Cannot reach HMI. Check Wi-Fi and the Python server on the Pi.");
    if (error instanceof SyntaxError) throw new Error("Unexpected server response. Check the HMI address.");
    throw error;
  } finally {
    clearTimeout(timer);
  }
}
 
async function checkConnection() {
  if (checking || busy) return;
  checking = true;
  updateControls();
  const status = byId("connection-status");
  status.textContent = "Checking connection…";
  status.dataset.state = "checking";
  try {
    const result = await fetchJSON("/api/status");
    ready = result.ready === true;
    timeoutSeconds = Number.isFinite(result.timeout_seconds) ? result.timeout_seconds : 120;
    status.textContent = ready ? "LLM connected" : "LLM server unavailable";
    status.dataset.state = ready ? "ready" : "error";
    byId("model-name").textContent = result.model;
    speech.onPi = result.voice === "pi";
    byId("connection-detail").textContent = result.message;
  } catch (error) {
    ready = false;
    status.textContent = "HMI server unavailable";
    status.dataset.state = "error";
    byId("connection-detail").textContent = error.message;
  } finally {
    checking = false;
    updateControls();
  }
}
 
function appendMessage(role, text) {
  byId("empty-chat").hidden = true;
  const row = document.createElement("article");
  row.className = "message " + role;
  const avatar = document.createElement("div");
  avatar.className = "message-avatar";
  avatar.textContent = role === "user" ? "01" : "Z";
  avatar.setAttribute("aria-hidden", "true");
  const body = document.createElement("div");
  const name = document.createElement("p");
  name.className = "message-name";
  name.textContent = role === "user" ? "YOU" : "ZOE";
  const content = document.createElement("p");
  content.className = "message-content";
  // Treat user input and model output as text, never as HTML or executable commands.
  content.textContent = text;
  body.append(name, content);
  row.append(avatar, body);
  byId("messages").append(row);
  return row;
}
 
function trimHistory() {
  while (conversation.length > 12 || conversation.reduce((sum, item) => sum + item.content.length, 0) > 16000 || conversation.some(item => item.content.length > 12000)) {
    conversation.splice(0, 2);
  }
}
 
async function readReply(message, history, signal, onEvent) {
  const response = await fetch("/api/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ message, history, stream: true }),
    signal,
  });
  if (!response.ok) {
    const error = await response.json();
    throw new Error(typeof error.detail === "string" ? error.detail : "The server returned an error.");
  }
  // Also tolerate an older server during an update.
  if (response.headers.get("content-type")?.includes("application/json")) {
    const result = await response.json();
    if (typeof result.reply !== "string" || !result.reply.trim()) throw new Error("ZOE returned an empty answer.");
    onEvent({ type: "token", text: result.reply });
    return result;
  }
  if (!response.body) throw new Error("Your browser could not read the response. Refresh the page.");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let result = null;
  function receive(line) {
    if (!line.trim()) return;
    const event = JSON.parse(line);
    if (event.type === "error") throw new Error(event.detail || "The model could not answer.");
    if (event.type === "done") result = event;
    else onEvent(event);
  }
  try {
    while (!result) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      let newline;
      while ((newline = buffer.indexOf("\n")) !== -1) {
        receive(buffer.slice(0, newline));
        buffer = buffer.slice(newline + 1);
        if (result) break;
      }
      if (done) {
        if (!result) receive(buffer);
        break;
      }
    }
    if (!result) throw new Error("The connection ended before the answer was complete. Please try again.");
    return result;
  } finally {
    try { await reader.cancel(); } catch (_) { /* Connection may already be closed. */ }
    reader.releaseLock();
  }
}
 
byId("chat-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = byId("message").value.trim();
  if (!text || busy || checking || !ready) return;
  busy = true;
  stoppedByUser = false;
  activeRequest = new AbortController();
  updateControls();
  byId("chat-error").hidden = true;
  const userRow = appendMessage("user", text);
  byId("message").value = "";
  byId("thinking").hidden = false;
  byId("thinking-label").textContent = "ZOE is preparing a reply…";
  byId("elapsed").textContent = "";
  const start = Date.now();
  const clock = setInterval(() => { byId("elapsed").textContent = Math.floor((Date.now() - start) / 1000) + " s"; }, 1000);
  const deadline = setTimeout(() => activeRequest?.abort(), (timeoutSeconds + 10) * 1000);
  let assistantRow = null;
  let reply = "";
  let spokenUpTo = 0;
  stopSpeech();
  try {
    const result = await readReply(text, conversation, activeRequest.signal, (part) => {
      if (part.type === "status") byId("thinking-label").textContent = part.text;
      if (part.type === "token" && typeof part.text === "string") {
        reply += part.text;
        if (!assistantRow) assistantRow = appendMessage("assistant", "");
        assistantRow.querySelector(".message-content").textContent = reply;
        byId("thinking-label").textContent = "ZOE is replying…";
        spokenUpTo = speakFinishedSentences(reply, spokenUpTo, false);
      }
    });
    if (!reply.trim()) throw new Error("ZOE returned an empty answer.");
    if (result.truncated) {
      assistantRow.querySelector(".message-name").textContent = "ZOE · ASK TO CONTINUE";
    }
    conversation.push({ role: "user", content: text }, { role: "assistant", content: reply.trim() });
    trimHistory();
 
    speakFinishedSentences(reply, spokenUpTo, true);   // whatever is left after the last sentence
 
  } catch (error) {
    const interruptedRow = assistantRow || userRow;
    interruptedRow.classList.add("failed");
    interruptedRow.querySelector(".message-name").textContent =
      (assistantRow ? "ZOE" : "YOU") + (stoppedByUser ? " · STOPPED" : " · REPLY INCOMPLETE");
    if (!stoppedByUser) {
      byId("chat-error").textContent = error.name === "AbortError"
        ? "The request timed out. Check the Raspberry Pi and its internet connection."
        : error instanceof TypeError ? "Cannot reach HMI. Check Wi-Fi and the server on the Pi."
        : error instanceof SyntaxError ? "Unexpected server response. Refresh the page."
        : error.message;
      byId("chat-error").hidden = false;
    }
    byId("message").value = text;
  } finally {
    clearInterval(clock);
    clearTimeout(deadline);
    activeRequest = null;
    byId("thinking").hidden = true;
    busy = false;
    updateControls();
    byId("message").focus();
  }
});
 
byId("stop").addEventListener("click", () => {
  stopSpeech();
  if (!activeRequest) return;
  stoppedByUser = true;
  activeRequest.abort();
});
 
byId("message").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    byId("chat-form").requestSubmit();
  }
});
 
byId("new-chat").addEventListener("click", () => {
  if (busy) return;
  conversation.length = 0;
  stopSpeech();
  byId("messages").querySelectorAll(".message").forEach(row => row.remove());
  byId("empty-chat").hidden = false;
  byId("chat-error").hidden = true;
  byId("message").value = "";
  byId("message").focus();
});
byId("check-connection").addEventListener("click", checkConnection);
checkConnection();
 
 
// Voice input: the Pi records from its microphone (Jabra) and returns the text.
byId("mic").addEventListener("click", async () => {
  const mic = byId("mic");
  mic.disabled = true;
  mic.textContent = "…";
  byId("chat-error").hidden = true;
  try {
    const res = await fetch("/api/listen", { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Не удалось записать.");
    const heard = (data.text || "").trim();
    if (!heard) throw new Error("Я ничего не расслышала. Нажми на микрофон и повтори.");
    byId("message").value = heard;
    // Voice question: send it at once, no need to press Send.
    if (ready && !busy && !checking) byId("chat-form").requestSubmit();
    else byId("message").focus();
  } catch (error) {
    byId("chat-error").textContent = error.message;
    byId("chat-error").hidden = false;
  } finally {
    mic.disabled = false;
    mic.textContent = "🎤";
  }
});
 
// ---- Voice output, sentence by sentence -------------------------------------
// As soon as a sentence is finished it is sent to Fish Audio, while ZOE keeps writing.
// Clips are requested in parallel but always played in order.
// turn = one number per answer, seq = sentence number inside it: the Pi needs both to keep the order.
const speech = { queue: [], playing: false, audio: null, generation: 0, turn: 0, seq: 0, onPi: false };
 
function speakFinishedSentences(text, from, final) {
  const rest = text.slice(from);
  let cut = -1;
  const re = /[.!?…](?=\s|$)/g;
  let m;
  while ((m = re.exec(rest)) !== null) {
    // Skip abbreviations like "Mr." / "Z.O.E." and wait for at least ~25 characters.
    const word = rest.slice(0, m.index).split(/\s/).pop();
    if (/^(mr|mrs|dr|st|jr|vs|no|z\.o\.e|т\.е|т\.к)$/i.test(word) || word.length <= 1) continue;
    if (m.index + 1 >= 25) cut = m.index + 1;
  }
  if (final) cut = rest.length;
  if (cut <= 0) return from;
  const chunk = rest.slice(0, cut).trim();
  if (chunk) enqueueSpeech(chunk);
  return from + cut;
}
 
function enqueueSpeech(text) {
  const generation = speech.generation;
  const request = fetch("/api/speak", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text, turn: speech.turn, seq: speech.seq++ }),
  });
  if (speech.onPi) {               // the Pi plays the sentence itself; nothing to play in the browser
    request.catch(() => null);
    return;
  }
  const clip = request.then(res => res.ok ? res.blob() : null).then(blob => blob ? URL.createObjectURL(blob) : null).catch(() => null);
  speech.queue.push({ clip, generation });
  if (!speech.playing) playQueue();
}
 
async function playQueue() {
  speech.playing = true;
  while (speech.queue.length) {
    const { clip, generation } = speech.queue.shift();
    const url = await clip;
    if (!url || generation !== speech.generation) { if (url) URL.revokeObjectURL(url); continue; }
    await new Promise(done => {
      const audio = new Audio(url);
      speech.audio = audio;
      audio.onended = audio.onerror = done;
      audio.play().catch(done);
    });
    speech.audio = null;
    URL.revokeObjectURL(url);
  }
  speech.playing = false;
}
 
function stopSpeech() {
  speech.generation += 1;          // clips still loading for the old answer are skipped
  speech.queue.length = 0;
  if (speech.audio) { speech.audio.pause(); speech.audio = null; }
  speech.turn = Date.now();        // a new, bigger number: the Pi drops sentences of older answers
  speech.seq = 0;
  if (speech.onPi) {
    fetch("/api/speak/stop", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ turn: speech.turn }),
    }).catch(() => null);
  }
}
 
// Camera preview: shows the live stream while the camera is on.
(() => {
  setInterval(async () => {
    const cam = document.getElementById("cam");
    if (!cam) return;
    try {
      const status = await (await fetch("/api/camera/status")).json();
      const shown = cam.style.display !== "none";
      if (status.on && !shown) {
        cam.src = "/api/camera/stream?" + Date.now();
        cam.style.display = "block";
      } else if (!status.on && shown) {
        cam.removeAttribute("src");
        cam.style.display = "none";
      }
    } catch (error) {}
  }, 1500);
})();