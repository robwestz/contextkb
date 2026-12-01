// ContextKB Browser Bridge — lokal sändare till ContextKB på 127.0.0.1:8765
//
// Ser till att (1) sidan du går till blir en händelse direkt och (2) det går att skilja en sida du
// läste från en du bara passerade: när du lämnar en sida skickas hur länge du stod på den.
//
// Inställningar (tilläggets inställningssida, lagras i chrome.storage.local):
//   token       API-nyckeln från `ctxkb token`. Utan den skickas ingenting.
//   appName     Appnamnet som policyn matchar på. Sätt "chrome_canary" i Canary så att regeln
//               rule_chrome_canary_incognito kan träffa. Tomt = "edge" eller "chrome" automatiskt.
//   profileName Valfritt profilnamn, t.ex. "Work" (matchas av profile_pattern i policyn).
//
// Policy-motorn i ContextKB avgör sedan deterministiskt vad som lagras eller avvisas. Vistelsetid
// för en sida som policyn stoppat kastas av tjänsten, eftersom det då inte finns något besök att
// lägga den på.

const BASE_URL = "http://127.0.0.1:8765";
const DEFAULTS = { token: "", appName: "", profileName: "" };
const MIN_DWELL_SECONDS = 5;
const MAX_DWELL_SECONDS = 1800;
const IDLE_AFTER_SECONDS = 120;

let lastSentKey = "";

function detectApp() {
  return navigator.userAgent.includes("Edg/") ? "edge" : "chrome";
}

async function loadSettings() {
  const stored = await chrome.storage.local.get(DEFAULTS);
  return {
    token: (stored.token || "").trim(),
    appName: (stored.appName || "").trim() || detectApp(),
    profileName: (stored.profileName || "").trim() || null
  };
}

function classifyEvent(url) {
  if (!url) return "url_visit";
  if (/google\.[a-z.]+\/search\?/i.test(url)) return "search_query";
  if (/github\.com\/[^/]+\/[^/]+/i.test(url) && !/github\.com\/trending/i.test(url)) {
    return "repo_explore";
  }
  return "url_visit";
}

function isPage(tab) {
  // Webbsidor och lokala filer. Webbläsarens egna sidor (chrome://, edge://, about:) hoppas över.
  return Boolean(tab && tab.url && /^(https?|file):\/\//i.test(tab.url));
}

async function post(path, payload, token) {
  try {
    await fetch(BASE_URL + path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "Authorization": `Bearer ${token}` },
      body: JSON.stringify(payload)
    });
  } catch (_err) {
    // Tyst no-op om ContextKB-servern inte körs just nu
  }
}

// Sidan du står på och när du kom dit ligger i chrome.storage.session, så att uppgiften överlever
// att tilläggets bakgrundsprocess somnar.
async function closeCurrentPage(settings) {
  const { current } = await chrome.storage.session.get({ current: null });
  if (!current) return;
  await chrome.storage.session.remove("current");
  const seconds = Math.min((Date.now() - current.startedAt) / 1000, MAX_DWELL_SECONDS);
  if (settings.token && seconds >= MIN_DWELL_SECONDS) {
    await post("/dwell", { url: current.url, seconds: Math.round(seconds) }, settings.token);
  }
}

async function openPage(tab) {
  if (isPage(tab)) {
    await chrome.storage.session.set({ current: { url: tab.url, startedAt: Date.now() } });
  }
}

async function emitTab(tab) {
  const settings = await loadSettings();
  if (!settings.token) {
    return; // Ingen token inställd: ingenting lämnar webbläsaren.
  }
  const { current } = await chrome.storage.session.get({ current: null });
  if (current && isPage(tab) && current.url === tab.url) {
    return; // samma sida som redan är öppen: ingen ny händelse, tiden fortsätter löpa
  }
  await closeCurrentPage(settings);
  if (!isPage(tab)) {
    return;
  }
  await openPage(tab);

  const key = `${tab.incognito}|${tab.url}|${tab.title || ""}`;
  if (key === lastSentKey) return;
  lastSentKey = key;

  await post("/ingest", {
    session_id: "auto",
    source_type: "browser",
    kind: classifyEvent(tab.url),
    app_name: settings.appName,
    profile_name: settings.profileName,
    window_title: tab.title || "",
    is_incognito: Boolean(tab.incognito),
    url: tab.url,
    content: tab.title ? `${tab.title} (${tab.url})` : tab.url
  }, settings.token);
}

async function activeTabOfFocusedWindow() {
  const tabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  return tabs.length ? tabs[0] : null;
}

chrome.tabs.onActivated.addListener(async ({ tabId }) => {
  emitTab(await chrome.tabs.get(tabId));
});

chrome.tabs.onUpdated.addListener((_tabId, changeInfo, tab) => {
  if (changeInfo.status === "complete" && tab.active) {
    emitTab(tab);
  }
});

// Lämnar du webbläsaren eller datorn slutar tiden löpa; kommer du tillbaka börjar den om.
chrome.windows.onFocusChanged.addListener(async (windowId) => {
  if (windowId === chrome.windows.WINDOW_ID_NONE) {
    await closeCurrentPage(await loadSettings());
  } else {
    const tab = await activeTabOfFocusedWindow();
    const { current } = await chrome.storage.session.get({ current: null });
    if (!current) await openPage(tab);
  }
});

chrome.idle.setDetectionInterval(IDLE_AFTER_SECONDS);
chrome.idle.onStateChanged.addListener(async (state) => {
  if (state === "active") {
    await openPage(await activeTabOfFocusedWindow());
  } else {
    await closeCurrentPage(await loadSettings());
  }
});
