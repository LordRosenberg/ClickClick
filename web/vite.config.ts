import path from "node:path";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Dev server proxies /api to the Control API so the frontend and backend
// run independently during development. Build output goes to web/dist/ and
// is served by the Control API's StaticFiles mount in production.
// When the Control API runs with TLS (CLICKCLICK_API_SSL_CERTFILE), plain
// http:// requests are 308-redirected, which the dev proxy cannot follow —
// proxy straight to https and accept the self-signed dev cert instead.
const apiTls = Boolean(process.env.CLICKCLICK_API_SSL_CERTFILE);

export default defineConfig(({ mode }) => {
  const apiPort = process.env.CLICKCLICK_API_PORT ?? (mode === "desktop" ? "18080" : "8080");
  const apiTarget = `${apiTls ? "https" : "http"}://127.0.0.1:${apiPort}`;
  return {
    plugins: [react()],
    resolve: {
      alias: {
        "@": path.resolve(__dirname, "./src"),
      },
    },
    server: {
      host: "127.0.0.1",
      port: mode === "desktop" ? 5174 : 5173,
      strictPort: mode === "desktop",
      proxy: {
        "/api": {
          target: apiTarget,
          changeOrigin: true,
          secure: !apiTls,
          configure(proxy) {
            proxy.on("proxyReq", (forwarded, request) => {
              const { host, origin } = request.headersDistinct;
              const port = request.socket.localPort;
              // Translate only an exact same-origin request to this loopback dev server.
              if (port && host?.length === 1 && origin?.length === 1 &&
                  (host[0] === `127.0.0.1:${port}` || host[0] === `localhost:${port}`) &&
                  origin[0] === `http://${host[0]}`) {
                forwarded.setHeader("Origin", apiTarget);
              }
            });
          },
        },
      },
    },
    build: {
      outDir: "dist",
      emptyOutDir: true,
    },
  };
});
