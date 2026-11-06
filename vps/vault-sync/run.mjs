// Runs `ob sync --continuous` and leaves a mark for the bot's watch.
//
// While `ob` is connected it prints «Fully synced» every 30 seconds. Each such line rewrites
// SYNC_STATE (default /state/ok) with the time, so the bot can tell a client that lost its
// connection from one that is fine: the container keeps running in both cases.
// The output passes through unchanged, so `docker logs` and ops/status.sh see the same lines.
import { spawn } from "node:child_process";
import { renameSync, writeFileSync } from "node:fs";
import { createInterface } from "node:readline";

const STATE = process.env.SYNC_STATE || "/state/ok";
const OB = process.env.OB_BIN || "ob";

function mark() {
  const tmp = `${STATE}.tmp`;
  try {
    writeFileSync(tmp, `${new Date().toISOString()}\n`);
    renameSync(tmp, STATE); // atomic: the bot never reads half a line
  } catch (err) {
    console.error(`sync-state: ${err.message}`);
  }
}

const child = spawn(OB, ["sync", "--continuous", "--path", "/vault"], {
  stdio: ["ignore", "pipe", "pipe"],
});

let open = 2;
const done = { code: null, signal: null, exited: false };
function finish() {
  // Exit only after both streams are drained, or the last lines would be lost.
  if (open === 0 && done.exited) process.exit(done.code ?? (done.signal ? 1 : 0));
}

for (const [from, to] of [[child.stdout, process.stdout], [child.stderr, process.stderr]]) {
  const lines = createInterface({ input: from, crlfDelay: Infinity });
  lines.on("line", (line) => {
    to.write(`${line}\n`);
    if (line.includes("Fully synced")) mark();
  });
  lines.on("close", () => { open -= 1; finish(); });
}

for (const sig of ["SIGTERM", "SIGINT"]) process.on(sig, () => child.kill(sig));
child.on("error", (err) => { console.error(`sync-state: cannot start ${OB}: ${err.message}`); process.exit(1); });
child.on("exit", (code, signal) => { Object.assign(done, { code, signal, exited: true }); finish(); });
