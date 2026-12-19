import { execFileSync } from "node:child_process";
import { readFileSync, readdirSync, writeFileSync } from "node:fs";

const manifest = JSON.parse(readFileSync("release/manifest.json", "utf8"));
let sha = process.env.WORKERS_CI_COMMIT_SHA;
if (!sha) {
  try {
    sha = execFileSync("git", ["rev-parse", "HEAD"], { encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] }).trim();
  } catch {
    sha = manifest.git_sha;
  }
}
if (!/^[0-9a-f]{40}$/.test(sha)) throw new Error("Missing Git revision");
const release = JSON.parse(readFileSync("package.json", "utf8"));
if (release.version !== manifest.version) throw new Error("Release version mismatch");
const migration = readdirSync("src/wagvid_app/migrations").filter((name) => /^\d{4}_.+\.py$/.test(name)).sort().at(-1);
if (manifest.migration_heads.join() !== "wagvid_app." + migration.slice(0, -3)) {
  throw new Error("Release migration mismatch");
}
manifest.git_sha = sha;
writeFileSync("release/manifest.build.json", JSON.stringify(manifest, null, 2) + "\n");
console.log("Ai.WAGVID", manifest.version, sha);
