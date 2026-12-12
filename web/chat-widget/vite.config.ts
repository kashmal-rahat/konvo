import { copyFileSync, readFileSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";
import { defineConfig, type Plugin } from "vite";

function emitStaticHostPages(): Plugin {
  return {
    name: "riverbend-emit-host-pages",
    apply: "build",
    closeBundle() {
      const distDir = resolve(import.meta.dirname, "dist");
      for (const cssFile of ["demo.css", "embed-test.css"]) {
        copyFileSync(resolve(import.meta.dirname, cssFile), resolve(distDir, cssFile));
      }
      copyFileSync(
        resolve(import.meta.dirname, "src/voice/riverbend-voice-capture.js"),
        resolve(distDir, "riverbend-voice-capture.js")
      );
      for (const fileName of ["index.html", "embed-test.html"]) {
        const srcPath = resolve(import.meta.dirname, fileName);
        const raw = readFileSync(srcPath, "utf-8");
        const transformed = raw
          .replace('src="/src/index.ts"', 'src="/widget/riverbend-chat-widget.js"')
          .replace('href="/demo.css"', 'href="/widget/demo.css"')
          .replace('href="/embed-test.css"', 'href="/widget/embed-test.css"');
        writeFileSync(resolve(distDir, fileName), transformed, "utf-8");
      }
    },
  };
}

export default defineConfig({
  plugins: [emitStaticHostPages()],
  server: {
    port: 5173,
    proxy: {
      "/v1": {
        target: "http://127.0.0.1:8000",
        changeOrigin: false,
        ws: true,
      },
      "/health": {
        target: "http://127.0.0.1:8000",
        changeOrigin: false,
      },
    },
  },
  build: {
    outDir: "dist",
    emptyOutDir: true,
    sourcemap: true,
    target: "es2022",
    lib: {
      entry: resolve(import.meta.dirname, "src/index.ts"),
      name: "RiverbendChatWidget",
      formats: ["es"],
      fileName: () => "riverbend-chat-widget.js",
    },
    rollupOptions: {
      // Bundle Lit directly so host CMS pages embed a single self-contained ES module.
      external: [],
    },
  },
});
