// The page of the forms sends a package here, and this sends it to the owner in Telegram, with the buttons Accept and Reject.
// It keeps nothing: Telegram holds the package. So the reply is "good" only after Telegram has it.
// The free plan gives 10 ms of processor time for a request. So the package goes through as a stream, and nobody reads it here.
const MOST_BYTES = 19.5e6; // A bot can get a file of 20 MB or less.
const PREVIEW = 900; // Telegram permits 1024 characters below a file.
const BUTTONS = { inline_keyboard: [[{ text: "Accept", callback_data: "formyes" }, { text: "Reject", callback_data: "formno" }]] };

function same(one, two) {
  const [a, b] = [one, two].map(text => new TextEncoder().encode(text));
  return a.length === b.length && crypto.subtle.timingSafeEqual(a, b);
}

function preview(header) {
  try { return decodeURIComponent(header || "").slice(0, PREVIEW).toWellFormed(); } catch { return ""; }
}

async function toTelegram(request, size, env) {
  const mark = crypto.randomUUID(), encode = text => new TextEncoder().encode(text);
  const values = { chat_id: env.OWNER, caption: `Yêu cầu mới từ form:\n\n${preview(request.headers.get("X-Preview"))}`, reply_markup: JSON.stringify(BUTTONS) };
  const head = encode(Object.entries(values).map(([name, value]) => `--${mark}\r\nContent-Disposition: form-data; name="${name}"\r\n\r\n${value}\r\n`).join("")
    + `--${mark}\r\nContent-Disposition: form-data; name="document"; filename="request.zip"\r\nContent-Type: application/zip\r\n\r\n`);
  const tail = encode(`\r\n--${mark}--\r\n`);
  const { readable, writable } = new FixedLengthStream(head.length + size + tail.length);
  const write = async () => {
    const writer = writable.getWriter();
    await writer.write(head);
    writer.releaseLock();
    await request.body.pipeTo(writable, { preventClose: true });
    const last = writable.getWriter();
    await last.write(tail);
    await last.close();
  };
  const [reply] = await Promise.all([
    fetch(`${env.TELEGRAM || "https://api.telegram.org"}/bot${env.BOT_TOKEN}/sendDocument`, {
      method: "POST", headers: { "Content-Type": `multipart/form-data; boundary=${mark}` }, body: readable,
    }),
    write(),
  ]);
  return reply.ok && (await reply.json()).ok === true;
}

export default {
  async fetch(request, env) {
    const answer = status => new Response(null, { status, headers: {
      "Access-Control-Allow-Origin": env.PAGE, "Access-Control-Allow-Headers": "X-Code, X-Preview, Content-Type", "Access-Control-Max-Age": "86400",
    } });
    if (request.method === "OPTIONS") return answer(204);
    if (request.method !== "POST") return answer(405);
    if (!env.CODE || !same(request.headers.get("X-Code") || "", env.CODE)) return answer(403);
    const size = Number(request.headers.get("Content-Length"));
    if (!request.body || !(size > 0 && size <= MOST_BYTES)) return answer(413);
    try {
      return answer(await toTelegram(request, size, env) ? 200 : 502);
    } catch { // The address holds the token, so the error stays out of the log.
      return answer(502);
    }
  },
};
