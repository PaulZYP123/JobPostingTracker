import { defineConfig } from "vite";

export default defineConfig({
  server: {
    proxy: {
      "^/api/v1/companies/?(?:[?]|$)": {
        target: "http://127.0.0.1",
        bypass(req) {
          if (req.method !== "GET") return false;
        },
      },
    },
  },
});
