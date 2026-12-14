import { defineConfig } from "vite";

const proxyTarget = process.env.VITE_DEV_PROXY_TARGET || "http://127.0.0.1";

export default defineConfig({
  server: {
    proxy: {
      "/api": {
        target: proxyTarget,
        changeOrigin: false,
      },
    },
  },
});
