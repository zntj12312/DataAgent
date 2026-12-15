import { execFileSync } from "node:child_process"
import path from "node:path"
import tailwindcss from "@tailwindcss/vite"
import { tanstackRouter } from "@tanstack/router-plugin/vite"
import react from "@vitejs/plugin-react-swc"
import { defineConfig } from "vite"

function resolveBuild() {
  const supplied = process.env.VITE_DATAAGENT_BUILD
  if (supplied && /^[a-f0-9]{7,40}$/.test(supplied)) return supplied
  try {
    return execFileSync("git", ["rev-parse", "--short=12", "HEAD"], {
      cwd: import.meta.dirname,
      encoding: "utf8",
      stdio: ["ignore", "pipe", "ignore"],
    }).trim()
  } catch {
    return "local"
  }
}

process.env.VITE_DATAAGENT_BUILD = resolveBuild()

export default defineConfig(({ mode }) => ({
  build: {
    outDir: "../backend/app/frontend",
    emptyOutDir: true,
  },
  resolve: {
    alias: {
      "@": path.resolve(import.meta.dirname, "./src"),
    },
  },
  define:
    mode === "dataagent" ? { "import.meta.env.VITE_API_URL": '""' } : undefined,
  plugins: [
    ...(mode === "dataagent"
      ? []
      : [
          tanstackRouter({
            target: "react",
            autoCodeSplitting: true,
          }),
        ]),
    react(),
    tailwindcss(),
  ],
}))
