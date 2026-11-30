import { spawnSync } from "node:child_process";
import { createRequire } from "node:module";

const next = createRequire(import.meta.url).resolve("next/dist/bin/next");
const build = spawnSync(process.execPath, [next, "build", ...process.argv.slice(2)], { stdio: "inherit" });
if (build.status !== 0) process.exit(build.status ?? 1);
if (process.platform === "win32") await import("./export-route-segments.mjs");
