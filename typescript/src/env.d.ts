// Secrets (not in wrangler.jsonc, so `wrangler types` can't see them).
interface Env {
  OPENROUTER_API_KEY: string;
  ADMIN_TOKEN: string;
}
type WaitUntil = { waitUntil(p: Promise<unknown>): void };
