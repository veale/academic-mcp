import { describe, expect, it } from "vitest";
import { LinkQueue, clampMessage, doiUrl, fmtChars, retryMessage, selectionContext, sentSummary } from "./logic";

describe("LinkQueue", () => {
  it("opens one link at a time and never runs ahead", async () => {
    const q = new LinkQueue(["a", "b", "a", "c"]);
    expect(q.total).toBe(3);
    expect(q.label("DOI")).toBe("Open next DOI (1 of 3)");
    let release!: (v: boolean) => void;
    const opened: string[] = [];
    const first = q.next((u) => {
      opened.push(u);
      return new Promise<boolean>((r) => (release = r));
    });
    // A second click while the host dialog is pending does nothing.
    expect(await q.next(async () => true)).toBeNull();
    release(false); // dismissed: still advances
    expect(await first).toBe(false);
    expect(q.label("DOI")).toBe("Open next DOI (2 of 3)");
    await q.next(async (u) => (opened.push(u), true));
    await q.next(async (u) => (opened.push(u), true));
    expect(opened).toEqual(["a", "b", "c"]);
    expect(q.done).toBe(true);
    expect(await q.next(async () => true)).toBeNull();
  });
});

describe("messages", () => {
  it("retry message carries ids, not metadata, and fits Claude's limits", () => {
    const m = retryMessage("L-abcdefghijkl", ["10.1/a", "10.1/b"], ["p0123456789ab"]);
    expect(m).toContain("L-abcdefghijkl");
    expect(m).toContain("10.1/a, 10.1/b");
    expect(m.length).toBeLessThan(8000);
    expect(/\n{4,}/.test(m)).toBe(false);
  });
  it("clamps long text and runs of blank lines", () => {
    const m = clampMessage("x\n\n\n\n\n\ny" + "z".repeat(9000));
    expect(m.length).toBeLessThanOrEqual(7500);
    expect(m.startsWith("x\n\n\ny")).toBe(true);
  });
  it("selection context names DOIs or ids", () => {
    expect(selectionContext("L-x", [{ paper_id: "p1", doi: "10.1/a" }, { paper_id: "p2", doi: null }])).toContain("10.1/a, p2");
    expect(selectionContext("L-x", [])).toContain("cleared");
  });
});

describe("formatting", () => {
  it("encodes DOI urls per segment", () => {
    expect(doiUrl("10.1000/a b#c")).toBe("https://doi.org/10.1000/a%20b%23c");
  });
  it("summarises what was sent", () => {
    const base = { pct: null, body_chars: 0, total_chars: null, server_truncated: false, client_risk: [], deliveries: 1, sections_sent: [], sections_omitted: [], n_sent: 0, n_omitted: 0 };
    expect(sentSummary({ ...base, kind: "none" })).toBe("Nothing sent");
    expect(sentSummary({ ...base, kind: "full_text", pct: 25, body_chars: 1000, total_chars: 4000 })).toBe("Full text: 25% · 1.0k of 4.0k chars");
    expect(fmtChars(123456)).toBe("123k");
  });
});
