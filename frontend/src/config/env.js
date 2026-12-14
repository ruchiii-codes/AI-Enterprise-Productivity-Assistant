/**
 * Environment configuration.
 *
 * Every environment value is read here once. Previously the API base URL was
 * re-declared in eight separate files, so changing it meant eight edits and a
 * missed one failed silently at runtime.
 */

const DEFAULT_API_BASE_URL = "http://localhost:8000";

function readApiBaseUrl() {
  const configured = import.meta.env.VITE_API_BASE_URL;

  if (!configured) {
    // Local development is the only case where falling back is reasonable.
    if (import.meta.env.PROD) {
      console.warn(
        "VITE_API_BASE_URL is not set. Falling back to " +
          `${DEFAULT_API_BASE_URL}, which will not work in production.`
      );
    }

    return DEFAULT_API_BASE_URL;
  }

  // A trailing slash would produce "//chat" once paths are appended.
  return configured.replace(/\/+$/, "");
}

export const API_BASE_URL = readApiBaseUrl();

/**
 * The largest upload the server will accept, in bytes.
 *
 * Mirrors `client_max_body_size 20M` in .platform/nginx/conf.d/upload_size.conf.
 * nginx rejects an oversized body itself, before FastAPI is reached, and that
 * 413 carries no CORS headers -- so the browser refuses to let us read it and
 * `fetch` rejects with a bare "Failed to fetch". There is no response left to
 * turn into a message, which is why the size is checked here instead.
 *
 * Keep this in step with the nginx value. It is the limit, not a new one: a
 * file at or under 20 MB is still sent and still answered by the server.
 */
export const MAX_UPLOAD_BYTES = 20 * 1024 * 1024;

export const MAX_UPLOAD_LABEL = "20 MB";

export const TOKEN_STORAGE_KEY = "access_token";
export const CONVERSATION_STORAGE_KEY = "workmind_conversation_id";
export const THEME_STORAGE_KEY = "workmind_theme";
