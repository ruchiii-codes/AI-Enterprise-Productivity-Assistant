import { ApiError, api } from "./client";
import { MAX_UPLOAD_BYTES, MAX_UPLOAD_LABEL } from "../config/env";

/** The message shown for a file the server will not accept. */
export function oversizedUploadMessage(file) {
  const megabytes = (file.size / (1024 * 1024)).toFixed(1);

  return (
    `This file is ${megabytes} MB, which is over the ${MAX_UPLOAD_LABEL} ` +
    `upload limit. Please upload a smaller PDF.`
  );
}

export function getConversationDocuments(conversationId) {
  return api.get(`/documents/?conversation_id=${conversationId}`, {
    errorMessage: "Failed to fetch conversation documents.",
  });
}

export function getDocuments() {
  // Note the trailing slash: "/documents" only worked via a 307 redirect.
  return api.get("/documents/", {
    errorMessage: "Failed to fetch documents.",
  });
}

/**
 * Upload a PDF.
 *
 * `conversationId` is optional: the Knowledge page uploads to the library
 * without a conversation, so the field must be omitted rather than sent as
 * the string "undefined".
 */
export function uploadDocument(file, conversationId) {
  // Checked before the request, because afterwards there is nothing to read.
  // nginx rejects an oversized body with a 413 that carries no CORS headers,
  // so the browser blocks the response and `fetch` rejects with "Failed to
  // fetch" -- which is what the user was being shown for a file that was
  // simply too large. Rejecting here gives them the limit and the file's own
  // size instead, and saves uploading megabytes that will be discarded.
  //
  // 413 is still handled in `client.js` for the case where the request does
  // reach a server that answers with CORS headers attached.
  if (file.size > MAX_UPLOAD_BYTES) {
    return Promise.reject(new ApiError(oversizedUploadMessage(file), 413));
  }

  const formData = new FormData();
  formData.append("file", file);

  if (conversationId !== undefined && conversationId !== null) {
    formData.append("conversation_id", conversationId);
  }

  return api.post("/upload/", formData, {
    errorMessage: "Unable to upload the document.",
  });
}
