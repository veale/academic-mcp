import { defineConfig } from "vite";
import { viteSingleFile } from "vite-plugin-singlefile";

// One self-contained HTML document: the MCP Apps host serves it from
// resources/read, and the view's CSP allows no network at all.
export default defineConfig({
  plugins: [viteSingleFile()],
  build: {
    outDir: "../ledger_view_dist",
    emptyOutDir: true,
    target: "es2022",
  },
  test: {
    environment: "jsdom",
  },
});
