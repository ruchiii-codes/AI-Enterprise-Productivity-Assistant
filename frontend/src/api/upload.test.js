/**
 * An oversized upload must explain the limit, not fail opaquely.
 *
 * Reported: a PDF over the limit returned HTTP 413 from the server and the
 * user was shown "Failed to fetch".
 *
 * nginx enforces `client_max_body_size 20M` and rejects the body itself,
 * before FastAPI runs. That 413 carries no CORS headers, so the browser
 * refuses to let the page read it and `fetch` rejects with a bare TypeError
 * -- there is no response object left to turn into a message. The size is
 * therefore checked before the request, and the raw network rejection is
 * given a readable message in case anything else produces one.
 *
 * The limit itself is unchanged.
 */

import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError, request } from "./client";
import { oversizedUploadMessage, uploadDocument } from "./documents";
import { MAX_UPLOAD_BYTES } from "../config/env";

/** A File-like stand-in: only `size`, `name` and `type` are read. */
function pdfOfSize(bytes, name = "resume.pdf") {
  return { name, type: "application/pdf", size: bytes };
}

describe("upload size limit", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("is 20 MB, unchanged", () => {
    expect(MAX_UPLOAD_BYTES).toBe(20 * 1024 * 1024);
  });

  it("rejects a file over the limit before sending it", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");

    await expect(
      uploadDocument(pdfOfSize(MAX_UPLOAD_BYTES + 1))
    ).rejects.toBeInstanceOf(ApiError);

    // The point of checking client-side: nothing was uploaded.
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("explains the limit and the file's own size", async () => {
    await expect(
      uploadDocument(pdfOfSize(25 * 1024 * 1024))
    ).rejects.toThrow(/25\.0 MB.*20 MB upload limit/);
  });

  it("does not say 'Failed to fetch'", async () => {
    await expect(
      uploadDocument(pdfOfSize(30 * 1024 * 1024))
    ).rejects.not.toThrow(/failed to fetch/i);
  });

  it("reports the refusal as a 413", async () => {
    await uploadDocument(pdfOfSize(MAX_UPLOAD_BYTES + 1)).catch((error) => {
      expect(error.status).toBe(413);
    });
  });

  it("sends a file exactly at the limit", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue({
      ok: true,
      status: 200,
      text: async () => JSON.stringify({ message: "ok" }),
    });

    await uploadDocument(pdfOfSize(MAX_UPLOAD_BYTES), 7);

    expect(fetchSpy).toHaveBeenCalledOnce();
  });

  it("sends an ordinary file", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue({
      ok: true,
      status: 200,
      text: async () => JSON.stringify({ message: "ok" }),
    });

    await uploadDocument(pdfOfSize(2 * 1024 * 1024), 7);

    expect(fetchSpy).toHaveBeenCalledOnce();
  });

  it("builds a message naming both sizes", () => {
    const message = oversizedUploadMessage(pdfOfSize(21.5 * 1024 * 1024));

    expect(message).toContain("21.5 MB");
    expect(message).toContain("20 MB");
  });
});

describe("network-level failures", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("turns a blocked response into a readable message", async () => {
    vi.spyOn(globalThis, "fetch").mockRejectedValue(
      new TypeError("Failed to fetch")
    );

    await expect(request("/upload/", { auth: false })).rejects.toThrow(
      /could not reach the server/i
    );
  });

  it("does not leak the raw fetch message", async () => {
    vi.spyOn(globalThis, "fetch").mockRejectedValue(
      new TypeError("Failed to fetch")
    );

    await expect(request("/upload/", { auth: false })).rejects.not.toThrow(
      /failed to fetch/i
    );
  });

  it("still lets an abort through untouched", async () => {
    const aborted = new Error("aborted");
    aborted.name = "AbortError";

    vi.spyOn(globalThis, "fetch").mockRejectedValue(aborted);

    await expect(request("/chat", { auth: false })).rejects.toThrow(
      /aborted/
    );
  });

  it("explains a 413 that does reach us with CORS headers", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue({
      ok: false,
      status: 413,
      // nginx's HTML error page, with no `detail` to find.
      text: async () => "<html><body>413 Request Entity Too Large</body></html>",
    });

    await expect(request("/upload/", { auth: false })).rejects.toThrow(
      /upload limit is 20 MB/
    );
  });
});
