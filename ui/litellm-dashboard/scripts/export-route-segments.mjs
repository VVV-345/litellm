import { copyFileSync, globSync } from "node:fs";
import { join, sep } from "node:path";

// Next's Windows export can embed path separators in an otherwise flat segment filename.
for (const source of globSync("**/__next.*/**/*.txt", { cwd: "out" })) {
  const parts = source.split(sep);
  const index = parts.findIndex((part) => part.startsWith("__next."));
  const filename = parts.slice(index).join(".");
  copyFileSync(join("out", source), join("out", ...parts.slice(0, index), filename));
}
