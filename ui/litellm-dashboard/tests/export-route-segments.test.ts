import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { expect, it, onTestFinished } from "vitest";

it("serves nested export segments at the filenames requested by the client router", () => {
  const cwd = mkdtempSync(join(tmpdir(), "dashboard-export-"));
  onTestFinished(() => rmSync(cwd, { recursive: true, force: true }));
  const route = join(cwd, "out", "logs");
  const nested = join(route, "__next.!group", "logs");
  mkdirSync(nested, { recursive: true });
  writeFileSync(join(nested, "__PAGE__.txt"), "page payload");
  writeFileSync(join(route, "__next._tree.txt"), "route tree");
  const script = fileURLToPath(new URL("../scripts/export-route-segments.mjs", import.meta.url));
  execFileSync(process.execPath, [script], { cwd });
  expect(readFileSync(join(route, "__next.!group.logs.__PAGE__.txt"), "utf8")).toBe("page payload");
  expect(readFileSync(join(route, "__next._tree.txt"), "utf8")).toBe("route tree");
});
