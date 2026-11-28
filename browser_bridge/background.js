// ContextKB Browser Bridge — lokal sändare till 127.0.0.1:8765/ingest
// Policy-motorn i ContextKB avgör sedan deterministiskt vad som lagras eller droppas
// (t.ex. chrome_canary + is_incognito=true).

const INGEST_URL = "http://127.0.0.1:8765/ingest";
const APP_NAME = navigator.userAgent.includes("Edg/") ? "edge" : "chrome";

let lastSentKey = "";

function classifyEvent(url) {
  if (!url) return "url_visit";
  if (/google\.[a-z.]+\/search\?/i.test(url)) return "search_query";
  if (/github\.com\/[^/]+\/[^/]+/i.test(url) && !/github\.com\/trending/i.test(url)) {
    return "repo_explore";
  }
  return "url_visit";
}

async function emitTab(tab) {
  if (!tab || !tab.url || tab.url.startsWith("chrome://") || tab.url.startsWith("about:")) {
    return;
  }
  const key = `${tab.incognito}|${tab.url}|${tab.title || ""}`;
  if (key === lastSentKey) return;
  lastSentKey = key;

  const payload = {
    session_id: "browser_live",
    source_type: "browser",
    kind: classifyEvent(tab.url),
    app_name: APP_NAME,
    window_title: tab.title || "",
    is_incognito: Boolean(tab.incognito),
    url: tab.url,
    content: tab.title ? `${tab.title} (${tab.url})` : tab.url
  };

  try {
    await fetch(INGEST_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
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
