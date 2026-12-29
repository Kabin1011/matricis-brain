// The daemon puts this text in each dashboard page.
// Token sources, in this order: the URL fragment, the token that the daemon puts in the page
// when the user opens the page directly (D-013), and localStorage (D-012).
const TOKEN_KEY = "matricis-token";
const OPEN_HELP = " Open the dashboard from the tray menu or run: matricis ui";
function pageToken() {
  const meta = document.querySelector('meta[name="matricis-token"]');
  return meta && meta.content ? meta.content : null;
}
function token() {
  const query = new URLSearchParams(location.hash.slice(1));
  const value = query.get("token") || pageToken() || localStorage.getItem(TOKEN_KEY) || sessionStorage.getItem(TOKEN_KEY);
  if (value) { localStorage.setItem(TOKEN_KEY, value); sessionStorage.removeItem(TOKEN_KEY); }
  if (location.hash) history.replaceState(null, "", location.pathname + location.search);
  return value;
}
async function get(path) {
  const value = token();
  if (!value) throw Error("The dashboard token is missing." + OPEN_HELP);
  const response = await fetch(path, { headers: { Authorization: "Bearer " + value } });
  if (response.status === 401) {
    if (localStorage.getItem(TOKEN_KEY) === value) localStorage.removeItem(TOKEN_KEY);
    throw Error("The dashboard token is not valid (401)." + OPEN_HELP);
  }
  if (!response.ok) throw Error("The dashboard request failed (" + response.status + ").");
  return response.json();
}
// EventSource cannot send the bearer header. Keep the token out of URLs.
async function streamTurns(number, signal, update) {
  const response = await fetch("/v0/ui/tasks/" + number + "/stream", {
    headers: { Authorization: "Bearer " + token() }, signal, cache: "no-store"
  });
  if (!response.ok) throw Error("The conversation is unavailable.");
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let tail = "";
  try {
    while (!signal.aborted) {
      const { value, done } = await reader.read();
      if (done) break;
      const lines = (tail + value).split("\n");
      tail = lines.pop();
      for (const line of lines) if (line.startsWith("data:")) update(JSON.parse(line.slice(5)));
    }
  } finally {
    await reader.cancel();
  }
}
