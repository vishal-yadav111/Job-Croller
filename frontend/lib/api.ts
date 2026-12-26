// Tiny API client. The API URL and token live in localStorage (set on the Settings page), so one build
// works against any backend. The token is the backend's API_TOKEN; the stack is bound to localhost.

const URL_KEY = "jobpilot.apiUrl";
const TOKEN_KEY = "jobpilot.apiToken";
export const DEFAULT_API_URL = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";

export function getApiUrl(): string {
  if (typeof window === "undefined") return DEFAULT_API_URL;
  return (localStorage.getItem(URL_KEY) || DEFAULT_API_URL).replace(/\/+$/, "");
}

export function getToken(): string {
  if (typeof window === "undefined") return "";
  return localStorage.getItem(TOKEN_KEY) || "";
}

export function saveConnection(url: string, token: string): void {
  localStorage.setItem(URL_KEY, url.trim().replace(/\/+$/, "") || DEFAULT_API_URL);
  if (token.trim()) localStorage.setItem(TOKEN_KEY, token.trim());
  else localStorage.removeItem(TOKEN_KEY);
  window.dispatchEvent(new Event("jobpilot:connection"));
}

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

function detail(body: unknown, fallback: string): string {
  if (body && typeof body === "object" && "detail" in body) {
    const d = (body as { detail: unknown }).detail;
    if (typeof d === "string") return d;
    if (Array.isArray(d)) {
      return d.map((e) => `${(e.loc || []).slice(1).join(".") || "body"}: ${e.msg}`).join("; ");
    }
  }
  return fallback;
}

export async function api<T>(path: string, init: RequestInit & { json?: unknown } = {}): Promise<T> {
  const headers = new Headers(init.headers);
  const token = getToken();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  let body = init.body;
  if (init.json !== undefined) {
    headers.set("Content-Type", "application/json");
    body = JSON.stringify(init.json);
  }
  let res: Response;
  try {
    res = await fetch(`${getApiUrl()}${path}`, { ...init, headers, body, cache: "no-store" });
  } catch {
    throw new ApiError(0, `Cannot reach the API at ${getApiUrl()}. Is the backend running?`);
  }
  if (res.status === 204) return undefined as T;
  const text = await res.text();
  let parsed: unknown = null;
  try {
    parsed = text ? JSON.parse(text) : null;
  } catch {
    parsed = text;
  }
  if (!res.ok) {
    const msg =
      res.status === 401 ? "Unauthorized: set the API token on the Settings page." : detail(parsed, `${res.status} ${res.statusText}`);
    throw new ApiError(res.status, msg);
  }
  return parsed as T;
}

export const post = <T,>(path: string, json?: unknown) => api<T>(path, { method: "POST", json: json ?? {} });

export function wsUrl(): string {
  const token = getToken();
  const base = getApiUrl().replace(/^http/, "ws");
  return `${base}/ws/events${token ? `?token=${encodeURIComponent(token)}` : ""}`;
}
