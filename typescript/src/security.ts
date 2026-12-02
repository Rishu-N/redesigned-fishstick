import { DurableObject } from "cloudflare:workers";

/** Keys look like `ork_` + 43 base64url chars (32 random bytes). */
const KEY_RE = /^ork_[A-Za-z0-9_-]{43}$/;

const FAIL_COOLDOWN_MS = 5_000; // one failed attempt per 5 seconds per IP
const FAIL_WINDOW_MS = 10 * 60_000; // count failures over 10 minutes...
const FAIL_LOCKOUT_THRESHOLD = 20; // ...and lock out an IP after 20 failures
const FAIL_LOCKOUT_MS = 15 * 60_000;

export interface KeyRecord {
  name: string;
  created_at: string;
  disabled?: boolean;
}

export async function sha256Hex(input: string): Promise<string> {
  const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(input));
  return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export function extractKey(req: Request): string | null {
  const auth = req.headers.get("authorization");
  if (auth?.toLowerCase().startsWith("bearer ")) return auth.slice(7).trim();
  return req.headers.get("x-api-key")?.trim() || null;
}

// Short in-isolate cache so hot keys don't hit KV on every request.
const keyCache = new Map<string, { at: number; rec: KeyRecord | null }>();

export async function lookupKey(env: Env, key: string | null): Promise<{ hash: string; rec: KeyRecord } | null> {
  if (!key || !KEY_RE.test(key)) return null;
  const hash = await sha256Hex(key);
  const cached = keyCache.get(hash);
  let rec: KeyRecord | null;
  if (cached && Date.now() - cached.at < 60_000) rec = cached.rec;
  else {
    rec = await env.KV.get<KeyRecord>(`apikey:${hash}`, "json");
    keyCache.set(hash, { at: Date.now(), rec });
    if (keyCache.size > 1000) keyCache.clear();
  }
  if (!rec || rec.disabled) return null;
  return { hash, rec };
}

export function clientIp(req: Request): string {
  return req.headers.get("cf-connecting-ip") ?? "unknown";
}

/**
 * One instance per client IP. Tracks failed auth attempts:
 *  - after any failure, the IP must wait 5s before the next attempt (even with a valid key,
 *    so a blocked caller learns nothing about key validity);
 *  - 20 failures in 10 minutes => 15 minute lockout.
 */
export class AuthGuard extends DurableObject<Env> {
  private blockedUntil = 0;
  private failures: number[] = [];
  private loaded = false;

  private async load() {
    if (this.loaded) return;
    this.blockedUntil = (await this.ctx.storage.get<number>("blockedUntil")) ?? 0;
    this.failures = (await this.ctx.storage.get<number[]>("failures")) ?? [];
    this.loaded = true;
  }

  /** Returns ms the caller must still wait (0 = allowed). */
  async check(): Promise<number> {
    await this.load();
    return Math.max(0, this.blockedUntil - Date.now());
  }

  /** Records a failed attempt and returns the cooldown now in effect (ms). */
  async fail(): Promise<number> {
    await this.load();
    const now = Date.now();
    this.failures = this.failures.filter((t) => now - t < FAIL_WINDOW_MS);
    this.failures.push(now);
    const until = now + (this.failures.length >= FAIL_LOCKOUT_THRESHOLD ? FAIL_LOCKOUT_MS : FAIL_COOLDOWN_MS);
    this.blockedUntil = Math.max(this.blockedUntil, until);
    await this.ctx.storage.put({ blockedUntil: this.blockedUntil, failures: this.failures });
    // Clean up storage once the window has passed.
    await this.ctx.storage.setAlarm(now + FAIL_WINDOW_MS + 1000);
    return this.blockedUntil - now;
  }

  async alarm() {
    const now = Date.now();
    await this.load();
    this.failures = this.failures.filter((t) => now - t < FAIL_WINDOW_MS);
    if (!this.failures.length && this.blockedUntil < now) {
      await this.ctx.storage.deleteAll();
      this.blockedUntil = 0;
    }
  }
}

export const SECURITY_HEADERS: Record<string, string> = {
  "Strict-Transport-Security": "max-age=63072000; includeSubDomains; preload",
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "DENY",
  "Referrer-Policy": "no-referrer",
  "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
  "Cross-Origin-Resource-Policy": "same-origin",
  "Permissions-Policy": "interest-cohort=()",
  "Cache-Control": "no-store",
};
