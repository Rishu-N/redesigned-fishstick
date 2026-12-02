#!/usr/bin/env node
// Usage: npm run create-key -- <name> [--local|--remote]
// Generates an API key, stores ONLY its SHA-256 hash in KV, prints the key once.
import { randomBytes, createHash } from "node:crypto";
import { execFileSync } from "node:child_process";

const args = process.argv.slice(2);
const name = args.find((a) => !a.startsWith("--")) ?? "default";
if (!/^[\w.-]{1,64}$/.test(name)) { console.error("Name must be 1-64 chars of [A-Za-z0-9_.-]"); process.exit(1); }
const target = args.includes("--remote") ? "--remote" : "--local";

const key = "ork_" + randomBytes(32).toString("base64url");
const hash = createHash("sha256").update(key).digest("hex");
const record = JSON.stringify({ name, created_at: new Date().toISOString() });

execFileSync("npx", ["wrangler", "kv", "key", "put", "--binding", "KV", `apikey:${hash}`, record, target], { stdio: "inherit" });
console.log(`\nAPI key for "${name}" (${target.slice(2)}). Shown once, store it safely:\n\n  ${key}\n`);
console.log(`Revoke with: npx wrangler kv key delete --binding KV apikey:${hash} ${target}`);
