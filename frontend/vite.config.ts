import { userInfo } from "node:os";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

const server = "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [react()],
  // browsers cannot read the Windows user: take it from the PC running Vite
  define: { __WINDOWS_USER__: JSON.stringify(userInfo().username) },
  server: {
    // same origin for the browser, so the Python server needs no CORS
    proxy: { "/single_download": server, "/multiple_download": server, "/downloads": server, "/me": server },
  },
});
