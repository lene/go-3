import { svelte } from "@sveltejs/vite-plugin-svelte";
import { defineConfig } from "vitest/config";

// `npm run dev` serves the page with hot reload and sends /api to a training-dashboard on its
// default port; `npm run build` writes dist/, which training-dashboard serves.
export default defineConfig({
  plugins: [svelte()],
  server: {
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8765",
        // the dashboard serves only requests for its own host and origin
        changeOrigin: true,
        headers: { Origin: "http://127.0.0.1:8765" },
      },
    },
  },
  build: {
    outDir: "dist",
    emptyOutDir: true,
  },
  test: {
    include: ["src/**/*.test.ts"],
    environment: "node",
    coverage: {
      provider: "v8",
      include: ["src/lib/**/*.ts"],
      exclude: ["src/lib/**/*.test.ts"],
      reporter: ["text", "text-summary"],
    },
  },
});
