import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  server: {
    host: true,
    port: 5173,
    proxy: {
      // 本地 `npm run dev` 时把 /api 转给后端（docker compose 下由 nginx 代理，不走这里）
      "/api": {
        target: process.env.VITE_API_TARGET || "http://127.0.0.1:12600",
        changeOrigin: true,
      },
    },
  },
});
