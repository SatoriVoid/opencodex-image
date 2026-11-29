import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";

const { clients } = JSON.parse(
  readFileSync("/usr/local/share/opencodex/bundle.lock.json", "utf8"),
);

for (const [command, expected] of [
  ["codex", `codex-cli ${clients.codex.version}`],
  ["claude", `${clients.claude.version} (Claude Code)`],
]) {
  const result = spawnSync(command, ["--version"], { encoding: "utf8", stderr: "inherit" });
  if (result.status !== 0 || result.stdout?.trim() !== expected) {
    throw new Error(`${command} expected ${expected}, got ${result.stdout?.trim()} (exit ${result.status})`);
  }
  console.log(expected);
}

const help = spawnSync("codex", ["app-server", "--help"], { stderr: "inherit" });
if (help.status !== 0) {
  throw new Error("codex app-server --help failed");
}
