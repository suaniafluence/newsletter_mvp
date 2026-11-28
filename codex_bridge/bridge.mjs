// Pont stdin -> SDK Codex -> stdout (une ligne JSON).
// CODEX_HOME est fourni par l'appelant : chaque utilisateur a ses propres identifiants ChatGPT.
import { Codex } from "@openai/codex-sdk";

async function readStdin() {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  return JSON.parse(Buffer.concat(chunks).toString("utf8"));
}

function emit(obj) {
  process.stdout.write(JSON.stringify(obj) + "\n");
}

try {
  const { prompt, mode = "text", workingDirectory } = await readStdin();
  const codex = new Codex({ env: { ...process.env } });
  const thread = codex.startThread({
    workingDirectory,
    skipGitRepoCheck: true,
    sandboxMode: mode === "image" ? "workspace-write" : "read-only",
  });
  const turn = await thread.run(prompt);
  emit({ ok: true, text: turn.finalResponse ?? "" });
} catch (err) {
  emit({ ok: false, error: String(err?.message ?? err) });
  process.exitCode = 1;
}
