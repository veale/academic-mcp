// Pure helpers for the research report view (unit-tested; no DOM, no host).

export type Status =
  | "in_zotero"
  | "cached"
  | "fetched_now"
  | "abstract_only"
  | "failed"
  | "pending"
  | "found";

export interface Sent {
  kind: string;
  pct: number | null;
  body_chars: number;
  total_chars: number | null;
  server_truncated: boolean;
  client_risk: string[];
  deliveries: number;
  sections_sent: string[];
  sections_omitted: string[];
  n_sent: number;
  n_omitted: number;
}

export interface Row {
  paper_id: string;
  ledger_id: string;
  doi: string | null;
  title: string;
  authors: string[];
  authors_more: number;
  year: string | null;
  venue: string | null;
  url: string | null;
  status: Status;
  queries: string[];
  queries_more: number;
  sources: string[];
  best_rank: number | null;
  last_stage: string | null;
  last_reason: string | null;
  zotero: {
    present: boolean;
    prior: boolean;
    item_key: string | null;
    library: string | null;
    attachment: boolean | null;
    saved_by_academic: boolean;
    uri: string | null;
  };
  sent: Sent;
  retraction: { status: string; detail?: string } | null;
  cited_in_answer: boolean;
}

export interface Page {
  schemaVersion: number;
  ledger_ids: string[];
  title: string | null;
  generated_at: string;
  counts: Record<Status, number>;
  papers_total: number;
  queries: string[];
  calls: number;
  calls_flagged: number;
  saved_to_zotero: number;
  matching: number;
  page: number;
  pages: number;
  page_size: number;
  rows: Row[];
  failed_ids: string[];
  pending: number;
}

export const STATUS_LABEL: Record<Status, string> = {
  in_zotero: "From Zotero",
  cached: "Cached",
  fetched_now: "Fetched now",
  abstract_only: "Abstract only",
  failed: "Failed",
  pending: "Fetching…",
  found: "Listed, not read",
};

// A text marker as well as colour: status is never colour-only.
export const STATUS_ICON: Record<Status, string> = {
  in_zotero: "★",
  cached: "◆",
  fetched_now: "✓",
  abstract_only: "◐",
  failed: "✕",
  pending: "…",
  found: "○",
};

export const STATUS_ORDER: Status[] = [
  "failed",
  "pending",
  "abstract_only",
  "found",
  "fetched_now",
  "cached",
  "in_zotero",
];

export const REASON_LABEL: Record<string, string> = {
  not_oa: "not open access",
  http_401: "login required (401)",
  http_403: "blocked or subscription (403)",
  paywall_detected: "paywall",
  antibot_challenge: "anti-bot challenge",
  rate_limited_429: "rate limited (429)",
  timeout: "timed out",
  doi_unresolvable: "DOI did not resolve",
  pdf_parse_failed: "PDF could not be read",
  scanned_no_text_layer: "scanned, no text layer",
  html_abstract_only: "publisher page had only the abstract",
  licence_blocked: "licence blocks reuse",
  identity_mismatch: "source served a different work",
  not_found_404: "not found (404)",
  network_error: "network error",
  other: "other",
};

export const KIND_LABEL: Record<string, string> = {
  none: "Nothing",
  abstract_only: "Abstract",
  section_map: "Section list only",
  passages: "Matching passages",
  preview: "Preview",
  range: "Part of the text",
  sections: "Sections",
  full_text: "Full text",
};

export const RISK_LABEL: Record<string, string> = {
  claude_code_saved_to_file: "over 50,000 characters: Claude Code may have saved it to a file",
  claude_code_token_limit: "over Claude Code's default output limit: may have been cut",
  claude_ai_saved_to_file: "over ~150,000 characters: Claude may have saved it to a file",
};

export function fmtChars(n: number | null | undefined): string {
  if (n === null || n === undefined) return "?";
  if (n >= 10_000) return `${Math.round(n / 1000)}k`;
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
  return String(n);
}

export function authorsLine(r: Pick<Row, "authors" | "authors_more">): string {
  if (!r.authors.length) return "";
  const more = r.authors_more > 0 ? ` +${r.authors_more}` : "";
  return r.authors.join(", ") + more;
}

export function doiUrl(doi: string): string {
  return "https://doi.org/" + doi.split("/").map(encodeURIComponent).join("/");
}

/** Short description of what was sent to the model. */
export function sentSummary(s: Sent): string {
  const label = KIND_LABEL[s.kind] ?? s.kind;
  if (s.kind === "none") return "Nothing sent";
  if (s.kind === "abstract_only")
    return s.server_truncated ? `Abstract, first ${fmtChars(s.body_chars)} chars` : `Abstract (${fmtChars(s.body_chars)} chars)`;
  if (s.kind === "section_map") return "Section list only (no body text)";
  const pct = s.pct !== null ? `${s.pct}% · ` : "";
  return `${label}: ${pct}${fmtChars(s.body_chars)}${s.total_chars ? ` of ${fmtChars(s.total_chars)}` : ""} chars`;
}

/** Sequential opener: one link at a time, the next only after the last settled. */
export class LinkQueue {
  private items: string[];
  private index = 0;
  busy = false;
  constructor(urls: string[]) {
    this.items = [...new Set(urls)];
  }
  get total(): number {
    return this.items.length;
  }
  get position(): number {
    return Math.min(this.index + 1, this.items.length);
  }
  get done(): boolean {
    return this.index >= this.items.length;
  }
  label(noun = "link"): string {
    if (this.done) return `All ${this.total} ${noun}s opened`;
    return `Open next ${noun} (${this.position} of ${this.total})`;
  }
  /** Runs `open` on the next item; refuses while one is pending. */
  async next(open: (url: string) => Promise<boolean>): Promise<boolean | null> {
    if (this.busy || this.done) return null;
    this.busy = true;
    try {
      const ok = await open(this.items[this.index]);
      this.index += 1; // dismissed or opened, move on; the user can restart
      return ok;
    } finally {
      this.busy = false;
    }
  }
}

/** The user-role message asking Claude to re-read papers added to Zotero. */
export function retryMessage(ledgerId: string, dois: string[], otherIds: string[]): string {
  const parts = [
    `I've added these papers to Zotero: ${dois.length + otherIds.length} item(s) (research ledger ${ledgerId}).`,
  ];
  if (dois.length) parts.push(`DOIs: ${dois.join(", ")}`);
  if (otherIds.length) parts.push(`Ledger paper ids: ${otherIds.join(", ")}`);
  parts.push(
    "Please re-read them with Academic (pass the ledger_id), preferring the Zotero full text, " +
      "then revise your earlier answer where they change it, and say what changed.",
  );
  return clampMessage(parts.join("\n"));
}

/** Keep within Claude's ui/message limits: ≤8,000 chars, ≤3 consecutive line breaks. */
export function clampMessage(text: string, limit = 7500): string {
  let t = text.replace(/\n{4,}/g, "\n\n\n").replace(/[ \t]{65,}/g, " ");
  if (t.length > limit) t = t.slice(0, limit - 1) + "…";
  return t;
}

/** Context update for ui/update-model-context when rows are selected. */
export function selectionContext(ledgerId: string, rows: Pick<Row, "paper_id" | "doi">[]): string {
  if (!rows.length) return `The user cleared their selection in the research report (ledger ${ledgerId}).`;
  const ids = rows.map((r) => r.doi ?? r.paper_id);
  return clampMessage(
    `In the research report (ledger ${ledgerId}) the user has selected ${rows.length} paper(s): ${ids.join(", ")}`,
    4000,
  );
}

export function pickRows(rows: Row[], ids: Set<string>): Row[] {
  return rows.filter((r) => ids.has(r.paper_id));
}

export function hostOf(url: string | null | undefined): string {
  if (!url) return "";
  try {
    return new URL(url).host;
  } catch {
    return "";
  }
}
