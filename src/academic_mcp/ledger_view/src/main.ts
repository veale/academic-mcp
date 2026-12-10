import {
  App,
  applyDocumentTheme,
  applyHostFonts,
  applyHostStyleVariables,
  type McpUiHostContext,
} from "@modelcontextprotocol/ext-apps";
import "./style.css";
import {
  LinkQueue,
  REASON_LABEL,
  RISK_LABEL,
  STATUS_ICON,
  STATUS_LABEL,
  STATUS_ORDER,
  authorsLine,
  doiUrl,
  fmtChars,
  hostOf,
  retryMessage,
  selectionContext,
  sentSummary,
  type Page,
  type Row,
  type Status,
} from "./logic";

// ── State ───────────────────────────────────────────────────────────────
// Everything durable lives on the server; this is only what the view shows.
interface Modal {
  title: string;
  text: string;
  filename?: string;
  mimeType?: string;
  note?: string;
}
interface RetryState {
  step: "checking" | "checked" | "sent";
  results?: Array<{ paper_id: string; checked?: boolean; present?: boolean; attachment?: boolean; reason?: string }>;
  note?: string | null;
  error?: string;
}

const state = {
  ledgerIds: [] as string[],
  title: "",
  page: null as Page | null,
  error: "",
  loading: false,
  query: { page: 1, status: new Set<Status>(), q: "", sort: "found", descending: false },
  selected: new Set<string>(),
  rowsSeen: new Map<string, Row>(),
  expanded: new Map<string, unknown>(),
  modal: null as Modal | null,
  toast: "",
  links: null as LinkQueue | null,
  linkNoun: "DOI",
  retry: null as RetryState | null,
  displayMode: "inline" as string,
  cancelled: false,
};

const app = new App(
  { name: "Academic research report", version: "0.1.0" },
  { availableDisplayModes: ["inline", "fullscreen"] },
);

const root = document.getElementById("app")!;

// ── Host helpers (feature-detected) ─────────────────────────────────────
function caps() {
  return app.getHostCapabilities() ?? {};
}
function ctx(): McpUiHostContext {
  return app.getHostContext() ?? {};
}
function canFullscreen(): boolean {
  return (ctx().availableDisplayModes ?? []).includes("fullscreen");
}
function canDownload(): boolean {
  return Boolean((caps() as { downloadFile?: object }).downloadFile);
}
function canMessage(): boolean {
  return Boolean((caps() as { message?: object }).message);
}
function canUpdateContext(): boolean {
  return Boolean((caps() as { updateModelContext?: object }).updateModelContext);
}
function clipboardGranted(): boolean {
  const perms = (caps() as { sandbox?: { permissions?: { clipboardWrite?: object } } }).sandbox?.permissions;
  return Boolean(perms?.clipboardWrite);
}
function canOpenLinks(): boolean {
  return Boolean((caps() as { openLinks?: object }).openLinks);
}

async function callTool<T>(name: string, args: Record<string, unknown>): Promise<T> {
  const result = await app.callServerTool({ name, arguments: { ledger_ids: state.ledgerIds, ...args } });
  if (result.isError) {
    const text = (result.content ?? []).map((c) => ("text" in c ? c.text : "")).join(" ");
    throw new Error(text || `${name} failed`);
  }
  return result.structuredContent as T;
}

let toastTimer: number | undefined;
function toast(text: string) {
  state.toast = text;
  render();
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => {
    state.toast = "";
    render();
  }, 4000);
}

async function copyText(text: string, what: string, filename?: string, mimeType = "text/plain", done?: string) {
  if (clipboardGranted() && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      toast(done ?? `Copied ${what}.`);
      return;
    } catch {
      /* fall through to the manual copy box */
    }
  }
  state.modal = {
    title: `Copy ${what}`,
    text,
    filename,
    mimeType,
    note: "This host does not let the report write to your clipboard. The text is selected: press Ctrl+C (Cmd+C on a Mac).",
  };
  render();
}

async function download(text: string, filename: string, mimeType: string) {
  if (!canDownload()) {
    await copyText(text, filename, filename, mimeType);
    return;
  }
  try {
    const res = await app.downloadFile({
      contents: [{ type: "resource", resource: { uri: `file:///${filename}`, mimeType, text } }],
    });
    toast((res as { isError?: boolean }).isError ? "Download cancelled." : `Saved ${filename}.`);
  } catch (e) {
    toast(`Download failed: ${(e as Error).message}`);
  }
}

async function openUrl(url: string): Promise<boolean> {
  if (!canOpenLinks()) {
    await copyText(url, "link");
    return false;
  }
  try {
    const res = await app.openLink({ url });
    return !(res as { isError?: boolean }).isError;
  } catch {
    return false;
  }
}

// ── Data ────────────────────────────────────────────────────────────────
async function load(quiet = false) {
  if (!state.ledgerIds.length) return;
  if (!quiet) {
    state.loading = true;
    render();
  }
  try {
    const q = state.query;
    const page = await callTool<Page>("ledger_get", {
      page: q.page,
      page_size: state.displayMode === "fullscreen" ? 50 : 10,
      status: [...q.status],
      q: q.q,
      sort: q.sort,
      descending: q.descending,
    });
    state.page = page;
    state.title = state.title || page.title || "";
    for (const r of page.rows) state.rowsSeen.set(r.paper_id, r);
    state.error = "";
  } catch (e) {
    state.error = (e as Error).message;
  } finally {
    state.loading = false;
    render();
    schedulePoll();
  }
}

// Live updates while fetches are pending and the view is visible.
let pollTimer: number | undefined;
function schedulePoll() {
  window.clearTimeout(pollTimer);
  if (state.cancelled || !state.page || state.page.pending === 0 || document.hidden) return;
  pollTimer = window.setTimeout(() => void load(true), 4000);
}
document.addEventListener("visibilitychange", () => (document.hidden ? window.clearTimeout(pollTimer) : schedulePoll()));

async function toggleDetail(id: string) {
  if (state.expanded.has(id)) {
    state.expanded.delete(id);
    render();
    return;
  }
  state.expanded.set(id, "loading");
  render();
  try {
    const detail = await callTool<unknown>("ledger_paper_detail", { paper_id: id });
    state.expanded.set(id, detail);
  } catch (e) {
    state.expanded.set(id, { error: (e as Error).message });
  }
  render();
}

function selectedIds(): string[] {
  return [...state.selected];
}

function setSelected(ids: string[], on: boolean) {
  for (const id of ids) on ? state.selected.add(id) : state.selected.delete(id);
  render();
  if (canUpdateContext() && state.ledgerIds[0]) {
    const rows = [...state.selected].map((id) => state.rowsSeen.get(id) ?? { paper_id: id, doi: null });
    void app
      .updateModelContext({ content: [{ type: "text", text: selectionContext(state.ledgerIds[0], rows) }] })
      .catch(() => undefined);
  }
}

// ── Actions ─────────────────────────────────────────────────────────────
async function cite(kind: "biblatex" | "oscola", ids: string[]) {
  if (!ids.length) return toast("Select some papers first.");
  try {
    if (kind === "biblatex") {
      const r = await callTool<{ text: string; approximate: number }>("cite_biblatex", { paper_ids: ids });
      const note = r.approximate ? ` (${r.approximate} approximate: not in Zotero)` : "";
      await copyText(r.text, `BibLaTeX${note}`, "academic-papers.bib", "application/x-bibtex");
    } else {
      const r = await callTool<{ text: string; entries: Array<{ error?: string }> }>("cite_oscola_note", {
        paper_ids: ids,
      });
      const failed = r.entries.filter((e) => e.error).length;
      await copyText(r.text, `OSCOLA footnote${ids.length > 1 ? "s" : ""}${failed ? ` (${failed} could not be formatted)` : ""}`);
    }
  } catch (e) {
    toast((e as Error).message);
  }
}

async function exportAs(format: "dois" | "ris" | "bib", ids: string[]) {
  if (!ids.length) return toast("Select some papers first.");
  try {
    const r = await callTool<{ text: string; filename: string; mimeType: string; count: number }>("export_failed", {
      paper_ids: ids,
      format,
    });
    if (format === "dois") {
      if (!r.text) return toast("None of the selected papers has a DOI.");
      await copyText(r.text, `${r.count} DOI${r.count === 1 ? "" : "s"}`, r.filename);
    } else {
      await download(r.text, r.filename, r.mimeType);
    }
  } catch (e) {
    toast((e as Error).message);
  }
}

async function startLinks(ids: string[]) {
  const urls = ids
    .map((id) => state.rowsSeen.get(id))
    .filter((r): r is Row => Boolean(r?.doi))
    .map((r) => doiUrl(r.doi!));
  if (!urls.length) {
    // Rows on other pages: ask the server for their DOIs.
    try {
      const r = await callTool<{ text: string }>("export_failed", { paper_ids: ids, format: "dois" });
      urls.push(...r.text.split("\n").filter(Boolean).map(doiUrl));
    } catch (e) {
      return toast((e as Error).message);
    }
  }
  if (!urls.length) return toast("None of these papers has a DOI.");
  state.links = new LinkQueue(urls);
  render();
}

async function openNextLink() {
  const q = state.links;
  if (!q || q.busy) return;
  render();
  await q.next(openUrl);
  render();
  (document.querySelector("[data-key=next-link]") as HTMLElement | null)?.focus();
}

async function retryCheck(ids: string[]) {
  if (!ids.length) return toast("Select the papers you added to Zotero.");
  state.retry = { step: "checking" };
  render();
  try {
    const r = await callTool<{ results: RetryState["results"]; note: string | null }>("zotero_recheck", {
      paper_ids: ids,
    });
    state.retry = { step: "checked", results: r.results, note: r.note };
    void load(true);
  } catch (e) {
    state.retry = { step: "checked", error: (e as Error).message };
  }
  render();
}

async function retrySend() {
  const results = state.retry?.results ?? [];
  const ids = results.filter((r) => r.present).map((r) => r.paper_id);
  if (!ids.length) return toast("None of these papers is in Zotero yet.");
  let dois: string[] = [];
  try {
    const r = await callTool<{ text: string; without_doi: string[] }>("export_failed", { paper_ids: ids, format: "dois" });
    dois = r.text.split("\n").filter(Boolean);
    const others = r.without_doi ?? [];
    const text = retryMessage(state.ledgerIds[0], dois, others);
    const res = await app.sendMessage({ role: "user", content: [{ type: "text", text }] });
    if ((res as { isError?: boolean }).isError) {
      toast("Claude did not accept the message.");
    } else {
      state.retry = { ...state.retry!, step: "sent" };
      toast("Sent. Claude may ask you to confirm, or put the message in your message box to send.");
    }
  } catch (e) {
    toast((e as Error).message);
  }
  render();
}

async function goFullscreen() {
  if (!canFullscreen()) return;
  try {
    const r = await app.requestDisplayMode({ mode: "fullscreen" });
    // The host may already have announced the change (and we reloaded then).
    if (r.mode !== state.displayMode) {
      state.displayMode = r.mode;
      void load();
    }
  } catch {
    /* stays inline */
  }
}

// ── Rendering ───────────────────────────────────────────────────────────
type Child = Node | string | null | undefined | false;
function h(tag: string, attrs: Record<string, unknown> = {}, ...children: (Child | Child[])[]): HTMLElement {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null || v === false) continue;
    if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v as EventListener);
    else if (k === "class") el.className = String(v);
    else if (v === true) el.setAttribute(k, "");
    else el.setAttribute(k, String(v));
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(typeof c === "string" ? document.createTextNode(c) : c);
  }
  return el;
}

function button(label: string, onclick: () => void, attrs: Record<string, unknown> = {}) {
  return h("button", { type: "button", onclick, ...attrs }, label);
}

function chip(status: Status) {
  return h("span", { class: `chip s-${status}` }, h("span", { "aria-hidden": "true" }, STATUS_ICON[status] + " "), STATUS_LABEL[status]);
}

function summaryCounts(p: Page) {
  return h(
    "ul",
    { class: "counts", "aria-label": "Papers by status" },
    STATUS_ORDER.filter((s) => p.counts[s]).map((s) =>
      h(
        "li",
        {},
        h(
          "button",
          {
            type: "button",
            class: `chip s-${s}${state.query.status.has(s) ? " on" : ""}`,
            "aria-pressed": String(state.query.status.has(s)),
            onclick: () => {
              state.query.status.has(s) ? state.query.status.delete(s) : state.query.status.add(s);
              state.query.page = 1;
              void load();
            },
          },
          h("span", { "aria-hidden": "true" }, STATUS_ICON[s] + " "),
          `${STATUS_LABEL[s]}: ${p.counts[s]}`,
        ),
      ),
    ),
  );
}

function sentCell(r: Row) {
  const s = r.sent;
  const bar =
    s.pct !== null
      ? h(
          "span",
          { class: "bar", role: "img", "aria-label": `${s.pct}% of the full text sent` },
          h("span", { class: "fill", style: `width:${Math.max(2, s.pct)}%` }),
        )
      : null;
  const risks = s.client_risk.map((k) => h("li", { class: "warn" }, "⚠ " + (RISK_LABEL[k] ?? k)));
  if (s.server_truncated && s.kind !== "preview" && s.kind !== "abstract_only") risks.push(h("li", { class: "warn" }, "⚠ the server cut this text to its size limit"));
  const sections =
    s.n_sent || s.n_omitted
      ? h(
          "details",
          {},
          h("summary", {}, `Sections: ${s.n_sent} sent, ${s.n_omitted} not sent`),
          s.sections_sent.length ? h("p", {}, h("strong", {}, "Sent: "), s.sections_sent.join("; ")) : null,
          s.sections_omitted.length ? h("p", {}, h("strong", {}, "Not sent: "), s.sections_omitted.join("; ")) : null,
        )
      : null;
  return h("div", { class: "sent" }, h("div", {}, sentSummary(s)), bar, risks.length ? h("ul", { class: "risks" }, risks) : null, sections);
}

function zoteroCell(r: Row) {
  const z = r.zotero;
  const parts: Child[] = [
    h("span", {}, z.present ? "In Zotero" : "Not in Zotero"),
    z.present && z.attachment !== null ? h("span", {}, z.attachment ? " · has PDF" : " · no PDF") : null,
    z.saved_by_academic ? h("span", {}, " · saved by Academic") : null,
  ];
  const show = z.uri
    ? button(
        "Show in Zotero",
        () =>
          void copyText(
            z.uri!,
            "Zotero link (paste it into your browser's address bar to open the item in Zotero)",
            undefined,
            undefined,
            "Copied the zotero:// link. Paste it into your browser's address bar to open the item in Zotero.",
          ),
        { class: "link", title: z.uri },
      )
    : null;
  return h("div", {}, ...parts, show ? h("div", {}, show) : null);
}

function stageTimeline(detail: unknown) {
  if (detail === "loading") return h("p", { class: "muted" }, "Loading…");
  const d = detail as { error?: string; events?: Array<{ kind: string; at: string; tool: string; data: Record<string, unknown> }> };
  if (d.error) return h("p", { class: "warn" }, d.error);
  const items: HTMLElement[] = [];
  for (const e of d.events ?? []) {
    const when = new Date(e.at).toLocaleTimeString();
    if (e.kind === "discovery") {
      items.push(h("li", {}, `${when} · found by ${e.tool} for “${e.data.query}” (rank ${e.data.rank}; ${(e.data.sources as string[]).join(", ")})`));
    } else if (e.kind === "acquisition") {
      const stages = (e.data.stages as Array<Record<string, string | null>>) ?? [];
      items.push(
        h(
          "li",
          {},
          `${when} · ${e.data.background ? "background prewarm (not requested by Claude)" : e.tool}: ${e.data.outcome === "ok" ? `got text from ${e.data.source}` : "no full text"}`,
          h(
            "ol",
            { class: "stages" },
            stages.map((s) =>
              h(
                "li",
                { class: s.outcome === "ok" || s.outcome === "available" ? "ok" : "bad" },
                `${s.outcome === "ok" || s.outcome === "available" ? "✓" : "✕"} ${s.stage}: ${s.outcome}`,
                s.reason ? ` — ${REASON_LABEL[s.reason] ?? s.reason}` : "",
                s.url ? h("span", { class: "muted" }, ` at ${hostOf(s.url)}`) : null,
                s.detail && s.reason !== null && !String(s.detail).startsWith("HTTP") ? h("span", { class: "muted" }, ` (${s.detail})`) : null,
              ),
            ),
          ),
        ),
      );
    } else if (e.kind === "delivery") {
      const kind = String(e.data.kind);
      items.push(h("li", {}, `${when} · sent to model by ${e.tool}: ${kind}${e.data.pct !== null && e.data.pct !== undefined ? ` (${e.data.pct}%)` : ""}, ${fmtChars(e.data.body_chars as number)} chars`));
    } else if (e.kind === "zotero_save") {
      items.push(h("li", {}, `${when} · Zotero: ${e.data.status} (${e.data.item_key})`));
    } else if (e.kind === "zotero_recheck") {
      items.push(h("li", {}, `${when} · Zotero recheck: ${e.data.present ? (e.data.attachment ? "present with PDF" : "present, no PDF") : "not found"}`));
    } else if (e.kind === "retraction") {
      items.push(h("li", { class: "warn" }, `${when} · ⚠ ${e.data.status}: ${e.data.detail ?? ""}`));
    }
  }
  return h("ol", { class: "timeline" }, items);
}

function rowView(r: Row) {
  const id = r.paper_id;
  const checked = state.selected.has(id);
  const failNote =
    r.status === "failed" && r.last_reason
      ? h("div", { class: "fail" }, `Stopped at ${r.last_stage ?? "?"}: ${REASON_LABEL[r.last_reason] ?? r.last_reason}`)
      : null;
  const doi = r.doi
    ? button(`doi:${r.doi}`, () => void openUrl(doiUrl(r.doi!)), { class: "link", "aria-label": `Open DOI ${r.doi}` })
    : null;
  const expanded = state.expanded.get(id);
  return h(
    "article",
    { class: `row${checked ? " selected" : ""}`, "aria-label": r.title },
    h(
      "div",
      { class: "sel" },
      h("input", {
        type: "checkbox",
        checked: checked,
        "aria-label": `Select ${r.title}`,
        onchange: (e: Event) => setSelected([id], (e.target as HTMLInputElement).checked),
      }),
    ),
    h(
      "div",
      { class: "main" },
      h("div", { class: "title" }, r.title, r.retraction ? h("span", { class: "chip s-failed" }, ` ⚠ ${r.retraction.status}`) : null, r.cited_in_answer ? h("span", { class: "chip s-cited" }, "❝ Cited in answer") : null),
      h("div", { class: "meta" }, [authorsLine(r), r.year, r.venue].filter(Boolean).join(" · ")),
      h("div", { class: "meta" }, doi, r.sources.length ? ` via ${r.sources.join(", ")}` : ""),
      r.queries.length
        ? h("details", {}, h("summary", {}, `Found by ${r.queries.length + r.queries_more} quer${r.queries.length + r.queries_more === 1 ? "y" : "ies"}`), h("ul", {}, r.queries.map((q) => h("li", {}, q))))
        : null,
    ),
    h("div", { class: "status" }, chip(r.status), failNote, h("button", { type: "button", class: "link", "aria-expanded": String(Boolean(expanded)), onclick: () => void toggleDetail(id) }, expanded ? "Hide history" : "Show history")),
    h("div", { class: "zot" }, zoteroCell(r)),
    h("div", { class: "sentcol" }, h("div", { class: "label" }, "Sent to model"), sentCell(r)),
    h(
      "div",
      { class: "acts" },
      button("Copy BibLaTeX", () => void cite("biblatex", [id])),
      button("Copy OSCOLA", () => void cite("oscola", [id])),
    ),
    expanded ? h("div", { class: "detail" }, stageTimeline(expanded)) : null,
  );
}

function bulkBar(p: Page) {
  const sel = selectedIds();
  const target = sel.length ? sel : p.failed_ids;
  const scope = sel.length ? `${sel.length} selected` : `all ${p.failed_ids.length} failed`;
  if (!target.length) return null;
  const linkBtn = state.links
    ? h(
        "span",
        { class: "group" },
        h(
          "button",
          {
            type: "button",
            "data-key": "next-link",
            disabled: state.links.busy || state.links.done,
            onclick: () => void openNextLink(),
          },
          state.links.busy ? "Waiting for the link dialog…" : state.links.label(state.linkNoun),
        ),
        button("Stop", () => {
          state.links = null;
          render();
        }),
      )
    : button("Open DOIs one by one", () => void startLinks(target));
  return h(
    "section",
    { class: "bulk", "aria-label": "Actions on papers" },
    h("div", { class: "scope" }, `Acting on ${scope}`),
    h(
      "div",
      { class: "buttons" },
      button("Copy DOIs", () => void exportAs("dois", target), {
        title: "One per line: paste into Zotero's “Add Item by Identifier” (magic wand)",
      }),
      button("Download .ris", () => void exportAs("ris", target)),
      button("Download .bib", () => void exportAs("bib", target)),
      linkBtn,
      button("Copy BibLaTeX", () => void cite("biblatex", target)),
      button("Copy OSCOLA", () => void cite("oscola", target)),
      button("I've added these to Zotero: retry", () => void retryCheck(target)),
    ),
    h(
      "p",
      { class: "hint" },
      "To get failed papers into Zotero: Copy DOIs, then in Zotero click the magic wand (“Add Item by Identifier”), paste them (one per line is fine) and press Enter. If Zotero does not attach PDFs itself, select the new items, right-click and choose “Find Available PDF”: it uses your own access settings.",
    ),
    retryPanel(),
  );
}

function retryPanel() {
  const r = state.retry;
  if (!r) return null;
  if (r.step === "checking") return h("div", { class: "retry" }, "Checking Zotero (syncing recent changes first)…");
  if (r.error) return h("div", { class: "retry warn" }, r.error);
  const res = r.results ?? [];
  const withPdf = res.filter((x) => x.attachment).length;
  const present = res.filter((x) => x.present).length;
  return h(
    "div",
    { class: "retry" },
    h("p", {}, `Zotero now has ${present} of ${res.length} (${withPdf} with a PDF).`, r.note ? ` ${r.note}` : ""),
    h(
      "ul",
      {},
      res.map((x) => {
        const row = state.rowsSeen.get(x.paper_id);
        return h("li", {}, `${x.attachment ? "✓ PDF" : x.present ? "◐ item, no PDF" : x.checked === false ? "— " + (x.reason ?? "") : "✕ not found"} · ${row?.title ?? x.paper_id}`);
      }),
    ),
    r.step === "sent"
      ? h("p", {}, "Message sent to Claude. It writes a revised answer below; it cannot edit its earlier reply.")
      : canMessage()
        ? h(
            "div",
            {},
            button("Ask Claude to re-read these and revise its answer", () => void retrySend(), { disabled: !present }),
            h("p", { class: "hint" }, "Claude will ask you to confirm, or put the request in your message box for you to send."),
          )
        : h("p", { class: "hint" }, `This host cannot take messages from the report. Tell Claude: “Re-read the papers I added to Zotero (ledger ${state.ledgerIds[0]}).”`),
  );
}

function toolbar() {
  const q = state.query;
  return h(
    "div",
    { class: "toolbar" },
    h("label", {}, "Search ", h("input", {
      type: "search",
      "data-key": "search",
      value: q.q,
      placeholder: "title, author, DOI, query",
      onchange: (e: Event) => {
        q.q = (e.target as HTMLInputElement).value;
        q.page = 1;
        void load();
      },
    })),
    h(
      "label",
      {},
      "Sort ",
      h(
        "select",
        {
          onchange: (e: Event) => {
            q.sort = (e.target as HTMLSelectElement).value;
            void load();
          },
        },
        ["found", "status", "title", "year", "sent"].map((s) =>
          h("option", { value: s, selected: q.sort === s }, { found: "Order found", status: "Status", title: "Title", year: "Year", sent: "Share sent" }[s]!),
        ),
      ),
    ),
    button(q.descending ? "↓ Descending" : "↑ Ascending", () => {
      q.descending = !q.descending;
      void load();
    }, { "aria-label": "Reverse sort order" }),
    h("label", {}, h("input", {
      type: "checkbox",
      checked: Boolean(state.page?.rows.length) && state.page!.rows.every((r) => state.selected.has(r.paper_id)),
      onchange: (e: Event) => setSelected(state.page?.rows.map((r) => r.paper_id) ?? [], (e.target as HTMLInputElement).checked),
    }), " Select page"),
    state.selected.size ? button(`Clear selection (${state.selected.size})`, () => setSelected([...state.selected], false)) : null,
  );
}

function pager(p: Page) {
  if (p.pages <= 1) return null;
  const go = (n: number) => {
    state.query.page = n;
    void load();
  };
  return h(
    "nav",
    { class: "pager", "aria-label": "Pages" },
    button("← Previous", () => go(p.page - 1), { disabled: p.page <= 1 }),
    h("span", {}, `Page ${p.page} of ${p.pages}`),
    button("Next →", () => go(p.page + 1), { disabled: p.page >= p.pages }),
  );
}

function modalView(m: Modal) {
  const ta = h("textarea", { readonly: true, rows: 10, "aria-label": m.title }) as HTMLTextAreaElement;
  ta.value = m.text;
  queueMicrotask(() => {
    ta.focus();
    ta.select();
  });
  return h(
    "div",
    { class: "modal", role: "dialog", "aria-modal": "true", "aria-label": m.title },
    h("h2", {}, m.title),
    m.note ? h("p", {}, m.note) : null,
    ta,
    h(
      "div",
      { class: "buttons" },
      m.filename && canDownload() ? button(`Download ${m.filename}`, () => void download(m.text, m.filename!, m.mimeType ?? "text/plain")) : null,
      button("Close", () => {
        state.modal = null;
        render();
      }),
    ),
  );
}

function headerView(p: Page) {
  const flagged = p.calls_flagged
    ? h("p", { class: "warn" }, `⚠ ${p.calls_flagged} result(s) were large enough that the client may have saved or cut them before Claude read them.`)
    : null;
  return h(
    "header",
    {},
    h("h1", {}, state.title || "Research report"),
    h(
      "p",
      { class: "muted" },
      `${p.papers_total} papers · ${p.queries.length} quer${p.queries.length === 1 ? "y" : "ies"} · ${p.calls} calls · ledger ${p.ledger_ids.join(", ")}`,
      p.pending ? ` · ${p.pending} still fetching (updating)` : "",
    ),
    summaryCounts(p),
    flagged,
    h("p", { class: "hint" }, "“Sent to model” is what the server sent. It cannot know what Claude read or relied on; “Cited in answer” appears only where Claude marked it."),
  );
}

function inlineView(p: Page) {
  return h(
    "div",
    { class: "inline" },
    headerView(p),
    h(
      "div",
      { class: "buttons" },
      canFullscreen() ? button("Open full report", () => void goFullscreen()) : null,
      p.failed_ids.length ? button(`Copy ${p.failed_ids.length} failed DOIs`, () => void exportAs("dois", p.failed_ids)) : null,
    ),
    canFullscreen() ? null : h("div", { class: "list" }, p.rows.map(rowView), pager(p)),
  );
}

function fullView(p: Page) {
  return h(
    "div",
    { class: "full" },
    headerView(p),
    bulkBar(p),
    toolbar(),
    h("p", { class: "muted" }, `${p.matching} matching`),
    h("div", { class: "list", role: "list" }, p.rows.map(rowView)),
    pager(p),
  );
}

function render() {
  // Keep keyboard focus across re-renders.
  const active = document.activeElement as HTMLElement | null;
  const key = active?.getAttribute("data-key") ?? null;
  const children: Child[] = [];
  if (state.error) children.push(h("p", { class: "warn", role: "alert" }, state.error));
  if (!state.page) {
    children.push(h("p", { class: "muted" }, state.loading ? "Loading research report…" : state.ledgerIds.length ? "" : "Waiting for the report…"));
  } else {
    children.push(state.displayMode === "fullscreen" ? fullView(state.page) : inlineView(state.page));
  }
  if (state.modal) children.push(modalView(state.modal));
  if (state.toast) children.push(h("div", { class: "toast", role: "status" }, state.toast));
  root.replaceChildren(...children.filter((c): c is Node => typeof c === "object" && c !== null));
  if (key) (root.querySelector(`[data-key="${key}"]`) as HTMLElement | null)?.focus();
}

// ── Host wiring ─────────────────────────────────────────────────────────
function applyContext(c: McpUiHostContext) {
  if (c.theme) applyDocumentTheme(c.theme);
  if (c.styles?.variables) applyHostStyleVariables(c.styles.variables);
  if (c.styles?.css?.fonts) applyHostFonts(c.styles.css.fonts);
  if (c.displayMode && c.displayMode !== state.displayMode) {
    state.displayMode = c.displayMode;
    if (state.ledgerIds.length) void load(true);
  }
}

app.ontoolinput = (params) => {
  const args = (params.arguments ?? {}) as { ledger_ids?: string[]; title?: string };
  if (args.title) state.title = args.title;
  if (args.ledger_ids?.length && !state.ledgerIds.length) state.ledgerIds = args.ledger_ids;
  render();
};

app.ontoolresult = (params) => {
  const sc = (params.structuredContent ?? {}) as { ledger_ids?: string[]; title?: string };
  if (params.isError) {
    state.error = (params.content ?? []).map((c) => ("text" in c ? c.text : "")).join(" ") || "The report could not be built.";
    render();
    return;
  }
  // Each view reads only its own ledgers, so older views keep working.
  if (sc.ledger_ids?.length) state.ledgerIds = sc.ledger_ids;
  if (sc.title) state.title = sc.title;
  void load();
};

app.ontoolcancelled = () => {
  state.error = "The report was cancelled.";
  render();
};

app.onteardown = async () => {
  state.cancelled = true;
  window.clearTimeout(pollTimer);
  return {};
};

app.addEventListener("hostcontextchanged", (c) => applyContext(c));

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && state.modal) {
    state.modal = null;
    render();
  }
});

void app.connect().then(() => {
  applyContext(ctx());
  render();
});
