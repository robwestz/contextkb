// Inställningssida för ContextKB Browser Bridge.

const STATUS_URL = "http://127.0.0.1:8765/status";
const DEFAULTS = { token: "", appName: "", profileName: "" };
const fields = ["token", "appName", "profileName"];

function show(message, ok) {
  const el = document.getElementById("result");
  el.textContent = message;
  el.className = ok ? "ok" : "fail";
}

async function load() {
  const stored = await chrome.storage.local.get(DEFAULTS);
  for (const name of fields) {
    document.getElementById(name).value = stored[name] || "";
  }
}

async function save() {
  const values = {};
  for (const name of fields) {
    values[name] = document.getElementById(name).value.trim();
  }
  await chrome.storage.local.set(values);
  show("Sparat.", true);
}

async function testConnection() {
  const token = document.getElementById("token").value.trim();
  if (!token) {
    show("Klistra in token först (kör 'ctxkb token').", false);
    return;
  }
  try {
    const resp = await fetch(STATUS_URL, { headers: { "Authorization": `Bearer ${token}` } });
    if (resp.ok) {
      show("Anslutningen fungerar.", true);
    } else if (resp.status === 401) {
      show("Servern svarar, men token är fel.", false);
    } else {
      show(`Servern svarade ${resp.status}.`, false);
    }
  } catch (_err) {
    show("Ingen kontakt. Kör 'ctxkb watch' eller 'ctxkb serve'.", false);
  }
}

document.addEventListener("DOMContentLoaded", load);
document.getElementById("save").addEventListener("click", save);
document.getElementById("test").addEventListener("click", testConnection);
