import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";

// Dev and preview share the same proxy, so a preview build against a
// local backend behaves like dev instead of failing silently (B9).
// For any other backend, set VITE_API_URL before building.
const proxy = {
  "/api": "http://localhost:8000",
  "/ws": { target: "ws://localhost:8000", ws: true },
};

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: { proxy },
  preview: { proxy },
  build: {
    rollupOptions: {
      input: {
        main: fileURLToPath(new URL("./index.html", import.meta.url)),
        app: fileURLToPath(new URL("./app.html", import.meta.url)),
      },
    },
  },
});
