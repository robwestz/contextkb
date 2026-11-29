// ContextKB Browser Bridge — lokal sändare till 127.0.0.1:8765/ingest
//
// Inställningar (tilläggets inställningssida, lagras i chrome.storage.local):
//   token       API-nyckeln från `ctxkb token`. Utan den skickas ingenting.
//   appName     Appnamnet som policyn matchar på. Sätt "chrome_canary" i Canary så att regeln
//               rule_chrome_canary_incognito kan träffa. Tomt = "edge" eller "chrome" automatiskt.
//   profileName Valfritt profilnamn, t.ex. "Work" (matchas av profile_pattern i policyn).
//
// Policy-motorn i ContextKB avgör sedan deterministiskt vad som lagras eller avvisas.

const INGEST_URL = "http://127.0.0.1:8765/ingest";
const DEFAULTS = { token: "", appName: "", profileName: "" };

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

async function emitTab(tab) {
  // Webbsidor och lokala filer skickas. Webbläsarens egna sidor (chrome://, edge://, about:) hoppas över.
  if (!tab || !tab.url || !/^(https?|file):\/\//i.test(tab.url)) {
    return;
  }
  const settings = await loadSettings();
  if (!settings.token) {
    return; // Ingen token inställd: ingenting lämnar webbläsaren.
  }
  const key = `${tab.incognito}|${tab.url}|${tab.title || ""}`;
  if (key === lastSentKey) return;
  lastSentKey = key;

  const payload = {
    session_id: "browser_live",
    source_type: "browser",
    kind: classifyEvent(tab.url),
    app_name: settings.appName,
    profile_name: settings.profileName,
    window_title: tab.title || "",
    is_incognito: Boolean(tab.incognito),
    url: tab.url,
    content: tab.title ? `${tab.title} (${tab.url})` : tab.url
  };

  try {
    await fetch(INGEST_URL, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Authorization": `Bearer ${settings.token}`
      },
      body: JSON.stringify(payload)
    });
  } catch (_err) {
    // Tyst no-op om ContextKB-servern inte körs just nu
  }
}

chrome.tabs.onActivated.addListener(async ({ tabId }) => {
  const tab = await chrome.tabs.get(tabId);
  emitTab(tab);
});

chrome.tabs.onUpdated.addListener((_tabId, changeInfo, tab) => {
  if (changeInfo.status === "complete" && tab.active) {
    emitTab(tab);
  }
});
