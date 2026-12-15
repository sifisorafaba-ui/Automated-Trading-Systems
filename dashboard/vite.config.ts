import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Built files are served by the API at /dashboard/. In development (npm run dev) the API
// calls are proxied to the FastAPI server on 127.0.0.1:8000.
const api = "http://127.0.0.1:8000";
const proxied = ["/auth", "/controls", "/accounts", "/market", "/signals", "/strategy",
  "/risk", "/news", "/trades", "/dashboard/overview", "/dashboard/market",
  "/dashboard/diagnostics", "/dashboard/latency", "/strategies", "/system",
  "/audit", "/health"];

export default defineConfig({
  base: "/dashboard/",
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    proxy: Object.fromEntries(proxied.map((p) => [p, api])),
  },
});
