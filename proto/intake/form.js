// The forms of the web page (form.html) and of the Matricis app (tasks.html). Each page has its own style.
// `FORMS` is forms.json. The program reads the text of the form: see `parse` in forms.py.
// `changed` gets a text for the user, or "" when only a value changed.
function requestForm(FORMS, root, changed) {
  const MOST_BYTES = 19e6; // Telegram gives a bot a file of 20 MB or less.
  const form = { kind: "bug", values: { bug: {}, change: {} }, files: [] };
  const fields = () => FORMS[form.kind].fields, values = () => form.values[form.kind];
  const value = field => (values()[field.key] || "").trim();
  const two = number => String(number).padStart(2, "0");
  const make = (name, more, ...children) => { const item = Object.assign(document.createElement(name), more); item.append(...children); return item; };
  const size = bytes => bytes < 1e6 ? Math.ceil(bytes / 1e3) + " KB" : (bytes / 1e6).toFixed(1) + " MB";
  const rows = new Map();

  function now() {
    const time = new Date();
    return `${time.getFullYear()}-${two(time.getMonth() + 1)}-${two(time.getDate())}T${two(time.getHours())}:${two(time.getMinutes())}`;
  }
  function zone(moment) { // A log uses UTC, so the text needs the offset.
    const minutes = -new Date(moment).getTimezoneOffset(), all = Math.abs(minutes);
    return `UTC${minutes < 0 ? "-" : "+"}${two(Math.floor(all / 60))}:${two(all % 60)}`;
  }
  function words(field) {
    const text = value(field);
    if (field.kind === "moment" && text) return `${text.replace("T", " ")} (${zone(text)})`;
    return field.kind === "files" ? [text, ...form.files.map(file => "File: " + file.name)].filter(Boolean).join("\n") : text;
  }
  function mark(field) {
    const row = rows.get(field.key), full = Boolean(words(field));
    row.classList.toggle("full", full);
    if (full) row.classList.remove("bad");
    for (const button of row.querySelectorAll(".picks button")) button.setAttribute("aria-pressed", button.textContent === value(field));
  }
  function change(field, text) {
    values()[field.key] = text;
    mark(field);
    changed("");
  }

  // Files. They stay in this page only, until the user downloads or sends the package.
  function add(files) {
    const field = fields().find(field => field.kind === "files");
    let problem = "";
    for (const file of files) {
      if (form.files.reduce((sum, item) => sum + item.size, file.size) > MOST_BYTES) {
        problem = `${file.name} is too large. All files together can have 19 MB.`;
        continue;
      }
      let name = file.name, number = 1; // A copied picture always has the name image.png.
      while (form.files.some(item => item.name === name)) name = `${++number}-${file.name}`;
      form.files.push(name === file.name ? file : new File([file], name, { type: file.type }));
    }
    list();
    mark(field);
    changed(problem);
  }
  function list() {
    const field = fields().find(field => field.kind === "files");
    rows.get(field.key).querySelector(".files").replaceChildren(...form.files.map(file => make("li", {}, make("span", { textContent: file.name }), make("small", { textContent: size(file.size) }),
      make("button", { type: "button", className: "button", textContent: "Remove", ariaLabel: "Remove " + file.name, onclick: () => { form.files.splice(form.files.indexOf(file), 1); list(); mark(field); changed(""); } }))));
  }
  document.addEventListener("paste", event => {
    if (!event.clipboardData.files.length || !root.offsetParent) return;
    event.preventDefault();
    add(event.clipboardData.files);
  });

  function row(field) {
    const id = "in-" + field.key, picks = field.options, name = make("label", { className: "name", htmlFor: id }, field.label);
    if (!field.required) name.append(" ", make("small", { textContent: "(optional)" }));
    const item = make("li", {}, name);
    if (field.hint) item.append(make("span", { className: "hint", id: "hint-" + field.key, textContent: field.hint }));
    let input = null;
    if (field.kind !== "choice") {
      input = make(["long", "files"].includes(field.kind) ? "textarea" : "input", { id, value: values()[field.key] || "", oninput: () => change(field, input.value) });
      if (input.localName === "input") {
        input.type = { moment: "datetime-local", day: "date" }[field.kind] || "text";
        input.onkeydown = event => { if (event.key === "Enter") event.preventDefault(); }; // It must not close the form.
      }
      if (field.hint) input.setAttribute("aria-describedby", "hint-" + field.key);
      item.append(input);
    }
    if (field.kind === "files") {
      const picker = make("input", { type: "file", multiple: true, ariaLabel: "Add files", onchange: () => { add(picker.files); picker.value = ""; } });
      item.append(picker, make("ul", { className: "files" }));
    }
    if (picks.length) item.append(make("div", { className: "picks", role: "group", ariaLabel: field.label }, ...picks.map((pick, index) => make("button", {
      type: "button", className: "button", id: input || index ? "" : id, textContent: pick, onclick: () => {
        const text = field.kind === "moment" ? now() : value(field) === pick ? "" : pick;
        if (input) input.value = text;
        change(field, text);
      },
    }))));
    rows.set(field.key, item);
    return item;
  }

  form.draw = (kind = form.kind) => {
    form.kind = kind;
    rows.clear();
    root.replaceChildren(...fields().map(row));
    list();
    fields().forEach(mark);
  };
  form.missing = () => fields().filter(field => field.required && !value(field));
  form.showMissing = () => {
    const empty = form.missing();
    empty.forEach(field => rows.get(field.key).classList.add("bad"));
    if (empty.length) rows.get(empty[0].key).scrollIntoView({ block: "center" });
    return empty;
  };
  form.empty = () => !fields().some(words);
  form.clear = () => { form.values[form.kind] = {}; form.files = []; form.draw(); };
  form.text = () => [`[${FORMS[form.kind].header}]`, ...fields().filter(field => words(field) || field.required)
    // The two spaces show that a line is not a new label.
    .map(field => `${field.label}: ${words(field).split("\n").join("\n  ")}`)].join("\n");

  // One ZIP file with the form and all files, so that the files always come with the correct form. It is not compressed.
  form.package = async () => {
    const entries = [["form.txt", new Blob([form.text()])], ...form.files.map(file => [file.name, file])];
    const parts = [], index = [];
    const bytes = pairs => { // Numbers with their size in bytes, little-endian.
      const view = new DataView(new ArrayBuffer(pairs.reduce((sum, [, length]) => sum + length, 0)));
      let at = 0;
      for (const [number, length] of pairs) { view[length === 4 ? "setUint32" : "setUint16"](at, number, true); at += length; }
      return view.buffer;
    };
    let place = 0;
    for (const [title, blob] of entries) {
      const name = new TextEncoder().encode(title), data = new Uint8Array(await blob.arrayBuffer());
      // Version 2.0, names in UTF-8, no compression, the date 1980-01-01, then the checksum and the sizes.
      const facts = [[20, 2], [0x800, 2], [0, 2], [0, 2], [0x21, 2], [crc(data), 4], [data.length, 4], [data.length, 4], [name.length, 2], [0, 2]];
      parts.push(bytes([[0x04034b50, 4], ...facts]), name, data);
      index.push(bytes([[0x02014b50, 4], [20, 2], ...facts, [0, 2], [0, 2], [0, 2], [0, 4], [place, 4]]), name);
      place += 30 + name.length + data.length;
    }
    const end = new Blob(index).size;
    return new Blob([...parts, ...index, bytes([[0x06054b50, 4], [0, 2], [0, 2], [entries.length, 2], [entries.length, 2], [end, 4], [place, 4], [0, 2]])], { type: "application/zip" });
  };
  const TABLE = Uint32Array.from({ length: 256 }, (_, number) => { for (let bit = 0; bit < 8; bit++) number = number & 1 ? 0xEDB88320 ^ number >>> 1 : number >>> 1; return number; });
  function crc(data) {
    let sum = -1;
    for (const byte of data) sum = TABLE[(sum ^ byte) & 255] ^ sum >>> 8;
    return ~sum >>> 0;
  }
  return form;
}
