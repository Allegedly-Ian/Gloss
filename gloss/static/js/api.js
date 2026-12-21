/**
 * REST API client for Gloss with AbortSignal support and structured errors.
 */

export class ApiError extends Error {
  constructor(message, status, code = "error") {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

async function requestJson(method, path, { body = undefined, signal = undefined } = {}) {
  const headers = { Accept: "application/json" };
  const init = { method, headers, signal };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  const resp = await fetch(path, init);
  const text = await resp.text();
  let data = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = { error: text };
    }
  }
  if (!resp.ok) {
    const msg = (data && data.error) || `HTTP ${resp.status}`;
    const code = (data && data.code) || "http_error";
    throw new ApiError(msg, resp.status, code);
  }
  return data;
}

function parseSseFrame(rawFrame) {
  const lines = rawFrame.split("\n");
  let eventName = "message";
  const dataLines = [];
  for (const rawLine of lines) {
    const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
    if (!line || line.startsWith(":")) continue;
    const colonIdx = line.indexOf(":");
    let field = line;
    let value = "";
    if (colonIdx !== -1) {
      field = line.slice(0, colonIdx);
      value = line.slice(colonIdx + 1);
      if (value.startsWith(" ")) value = value.slice(1);
    }
    if (field === "event") {
      eventName = value.trim() || "message";
    } else if (field === "data") {
      dataLines.push(value);
    }
  }
  if (dataLines.length === 0) return null;
  return { event: eventName, data: dataLines.join("\n") };
}

export const api = {
  getHealth: () => requestJson("GET", "/api/health"),
  getSettings: () => requestJson("GET", "/api/settings"),
  updateSettings: (patch) => requestJson("PUT", "/api/settings", { body: patch }),

  getSchedulerStatus: () => requestJson("GET", "/api/scheduler/status"),
  runSchedulerNow: (force = false) =>
    requestJson("POST", "/api/scheduler/run-now", { body: { force } }),

  listTemplates: () => requestJson("GET", "/api/templates"),
  listPapers: () => requestJson("GET", "/api/papers"),
  createPaper: (payload) => requestJson("POST", "/api/papers", { body: payload }),
  createSamplePaper: (template = null) =>
    requestJson("POST", "/api/papers/sample", {
      body: template ? { template } : {},
    }),
  importOutline: (payload) => requestJson("POST", "/api/papers/import", { body: payload }),
  parseOutline: (paperId, payload) =>
    requestJson("POST", `/api/papers/${paperId}/parse-outline`, { body: payload }),
  getPaper: (paperId) => requestJson("GET", `/api/papers/${paperId}`),
  getPaperDiagnostics: (paperId) => requestJson("GET", `/api/papers/${paperId}/diagnostics`),
  getPaperAccuracyPreview: (paperId) =>
    requestJson("GET", `/api/papers/${paperId}/accuracy-preview`),
  duplicatePaper: (paperId, payload = {}) =>
    requestJson("POST", `/api/papers/${paperId}/duplicate`, { body: payload }),
  updatePaper: (paperId, patch) => requestJson("PATCH", `/api/papers/${paperId}`, { body: patch }),
  deletePaper: (paperId) => requestJson("DELETE", `/api/papers/${paperId}`),

  createSection: (paperId, payload) =>
    requestJson("POST", `/api/papers/${paperId}/sections`, { body: payload }),
  updateSection: (sectionId, patch) =>
    requestJson("PATCH", `/api/sections/${sectionId}`, { body: patch }),
  moveSection: (sectionId, direction) =>
    requestJson("POST", `/api/sections/${sectionId}/move`, { body: { direction } }),
  deleteSection: (sectionId) => requestJson("DELETE", `/api/sections/${sectionId}`),

  createParagraph: (sectionId, payload = {}) =>
    requestJson("POST", `/api/sections/${sectionId}/paragraphs`, { body: payload }),
  updateParagraph: (paragraphId, patch) =>
    requestJson("PATCH", `/api/paragraphs/${paragraphId}`, { body: patch }),
  moveParagraph: (paragraphId, direction) =>
    requestJson("POST", `/api/paragraphs/${paragraphId}/move`, { body: { direction } }),
  getParagraphRollup: (paragraphId) =>
    requestJson("GET", `/api/paragraphs/${paragraphId}/rollup`),
  evaluateParagraphRollup: (paragraphId, payload = {}) =>
    requestJson("POST", `/api/paragraphs/${paragraphId}/rollup`, { body: payload }),
  deleteParagraph: (paragraphId) => requestJson("DELETE", `/api/paragraphs/${paragraphId}`),

  createPart: (paragraphId, payload = {}) =>
    requestJson("POST", `/api/paragraphs/${paragraphId}/parts`, { body: payload }),
  updatePart: (partId, patch) =>
    requestJson("PATCH", `/api/parts/${partId}`, { body: patch }),
  movePart: (partId, directionOrPayload) => {
    const body =
      typeof directionOrPayload === "object" && directionOrPayload !== null
        ? directionOrPayload
        : { direction: directionOrPayload };
    return requestJson("POST", `/api/parts/${partId}/move`, { body });
  },
  splitPart: (partId, payload = {}) =>
    requestJson("POST", `/api/parts/${partId}/split`, { body: payload }),
  mergePart: (partId, payload) =>
    requestJson("POST", `/api/parts/${partId}/merge`, { body: payload }),
  insertBridgePart: (partId, payload = {}) =>
    requestJson("POST", `/api/parts/${partId}/insert-bridge`, { body: payload }),
  listPartRevisions: (partId) => requestJson("GET", `/api/parts/${partId}/revisions`),
  createPartRevision: (partId, reason = "manual") =>
    requestJson("POST", `/api/parts/${partId}/revisions`, { body: { reason } }),
  restorePartRevision: (partId, revId, restoreJob = false) =>
    requestJson("POST", `/api/parts/${partId}/revisions/${revId}/restore`, {
      body: { restore_job: restoreJob },
    }),
  adoptPartExample: (partId) => requestJson("POST", `/api/parts/${partId}/adopt-example`, { body: {} }),
  deletePart: (partId) => requestJson("DELETE", `/api/parts/${partId}`),

  coachPart: (partId, { draft_text, seq }, signal) =>
    requestJson("POST", `/api/parts/${partId}/coach`, {
      body: { draft_text, seq },
      signal,
    }),
  streamCoachPart: async (
    partId,
    { draft_text, seq },
    {
      signal = undefined,
      onMeta = null,
      onDelta = null,
      onError = null,
      getFallbackSeq = null,
    } = {}
  ) => {
    let streamStartedOnServer = false;
    const fallbackToJson = () => {
      if (signal?.aborted) {
        const abortErr = new Error("Aborted");
        abortErr.name = "AbortError";
        throw abortErr;
      }
      const nextSeq =
        streamStartedOnServer && typeof getFallbackSeq === "function"
          ? getFallbackSeq()
          : seq;
      if (nextSeq === null) {
        return { part_id: partId, seq, stale: true };
      }
      return api.coachPart(partId, { draft_text, seq: nextSeq }, signal);
    };

    let resp;
    try {
      resp = await fetch(`/api/parts/${partId}/coach/stream`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Accept: "text/event-stream, application/json",
        },
        body: JSON.stringify({ draft_text, seq }),
        signal,
      });
    } catch (err) {
      if (signal?.aborted || (err && err.name === "AbortError")) throw err;
      return fallbackToJson();
    }

    if (!resp.ok) {
      const text = await resp.text();
      let data = null;
      if (text) {
        try {
          data = JSON.parse(text);
        } catch {
          data = { error: text };
        }
      }
      const code = (data && data.code) || "http_error";
      const msg = (data && data.error) || `HTTP ${resp.status}`;
      if (
        (resp.status === 404 && code !== "not_found") ||
        resp.status === 405 ||
        resp.status === 501
      ) {
        return fallbackToJson();
      }
      throw new ApiError(msg, resp.status, code);
    }

    const contentType = (resp.headers.get("Content-Type") || "").toLowerCase();
    if (!contentType.includes("text/event-stream")) {
      if (contentType.includes("application/json")) {
        return resp.json();
      }
      return fallbackToJson();
    }

    if (!resp.body || typeof resp.body.getReader !== "function") {
      return fallbackToJson();
    }

    // 200 text/event-stream means prepare_coach_request already advanced parts.coach_seq on the server.
    streamStartedOnServer = true;
    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    let donePayload = null;

    const handleFrameText = (frameText) => {
      const parsedFrame = parseSseFrame(frameText);
      if (!parsedFrame) return;
      const rawData = parsedFrame.data.trim();
      if (!rawData || rawData === "[DONE]") return;
      let payload;
      try {
        payload = JSON.parse(rawData);
      } catch {
        return;
      }
      if (parsedFrame.event === "meta" || parsedFrame.event === "start") {
        if (onMeta) onMeta(payload);
      } else if (parsedFrame.event === "delta") {
        if (onDelta) onDelta(payload);
      } else if (parsedFrame.event === "stale") {
        donePayload = { stale: true, ...payload };
      } else if (parsedFrame.event === "done") {
        donePayload = payload;
      } else if (parsedFrame.event === "error") {
        if (onError) onError(payload);
        throw new ApiError(
          payload.error || "Streaming coach error",
          payload.status || 502,
          payload.code || "llm_error"
        );
      }
    };

    let streamFinished = false;
    try {
      while (true) {
        const { value, done } = await reader.read();
        if (value) {
          buffer = (buffer + decoder.decode(value, { stream: true })).replace(/\r\n/g, "\n");
          let splitIdx = buffer.indexOf("\n\n");
          while (splitIdx !== -1) {
            const frame = buffer.slice(0, splitIdx);
            buffer = buffer.slice(splitIdx + 2);
            handleFrameText(frame);
            splitIdx = buffer.indexOf("\n\n");
          }
        }
        if (done) {
          streamFinished = true;
          buffer = (buffer + decoder.decode()).replace(/\r\n/g, "\n");
          if (buffer.trim()) {
            handleFrameText(buffer);
          }
          break;
        }
      }
    } catch (err) {
      if (signal?.aborted || (err && (err.name === "AbortError" || err instanceof ApiError))) {
        throw err;
      }
      return fallbackToJson();
    } finally {
      if (!streamFinished) {
        try {
          reader.cancel().catch(() => {});
        } catch {
          // Ignore cancel error on closed stream.
        }
      }
      try {
        reader.releaseLock();
      } catch {
        // Ignore already-released stream lock.
      }
    }

    if (donePayload !== null) {
      return donePayload;
    }
    return fallbackToJson();
  },
  generatePartExample: (partId, slot = null) =>
    requestJson("POST", `/api/parts/${partId}/generate-example`, {
      body: slot ? { slot } : {},
    }),
  generateSectionExamples: (sectionId, onlyMissing = true, slot = null) =>
    requestJson("POST", `/api/sections/${sectionId}/generate-examples`, {
      body: slot ? { only_missing: onlyMissing, slot } : { only_missing: onlyMissing },
    }),
  generatePaperExamples: (paperId, onlyMissing = true, slot = null) =>
    requestJson("POST", `/api/papers/${paperId}/generate-examples`, {
      body: slot ? { only_missing: onlyMissing, slot } : { only_missing: onlyMissing },
    }),

  checkPartAccuracy: (partId, force = true) =>
    requestJson("POST", `/api/parts/${partId}/accuracy-check`, { body: { force } }),
  verifyPartQuotes: (partId, payload = {}) =>
    requestJson("POST", `/api/parts/${partId}/verify-quotes`, { body: payload }),
  suggestPartReadings: (partId, payload = {}) =>
    requestJson("POST", `/api/parts/${partId}/suggest-readings`, { body: payload }),
  sweepPaperAccuracy: (paperId, force = false) =>
    requestJson("POST", `/api/papers/${paperId}/accuracy-sweep`, { body: { force } }),
  listPartEvaluations: (partId) =>
    requestJson("GET", `/api/parts/${partId}/evaluations`),

  connectLibrary: (forceReauth = false) =>
    requestJson("POST", "/api/library/connect", { body: { force_reauth: forceReauth } }),
  listLibraryDocuments: (query = "", limit = 60, offset = 0) =>
    requestJson(
      "GET",
      `/api/library/documents?query=${encodeURIComponent(query)}&limit=${limit}&offset=${offset}`
    ),
  getLibraryDocumentInfo: (docId) =>
    requestJson("GET", `/api/library/documents/${encodeURIComponent(docId)}`),
  searchLibrary: (payload) => requestJson("POST", "/api/library/search", { body: payload }),
  concordanceLibrary: (payload) =>
    requestJson("POST", "/api/library/concordance", { body: payload }),
  readLibraryPages: (payload) =>
    requestJson("POST", "/api/library/read-pages", { body: payload }),
  verifyLibraryQuote: (payload) =>
    requestJson("POST", "/api/library/verify-quote", { body: payload }),

  listReadings: (paperId, partId = null) => {
    const qs = partId ? `?part_id=${encodeURIComponent(partId)}` : "";
    return requestJson("GET", `/api/papers/${paperId}/readings${qs}`);
  },
  attachReading: (paperId, payload) =>
    requestJson("POST", `/api/papers/${paperId}/readings`, { body: payload }),
  updateReading: (readingId, patch) =>
    requestJson("PATCH", `/api/readings/${readingId}`, { body: patch }),
  refreshReading: (readingId) =>
    requestJson("POST", `/api/readings/${readingId}/refresh`),
  deleteReading: (readingId) => requestJson("DELETE", `/api/readings/${readingId}`),

  downloadExportUrl: (paperId, format, options = false) => {
    const opts =
      typeof options === "object" && options !== null
        ? options
        : { includePlaceholders: Boolean(options) };
    const mode = opts.mode || "clean";
    const placeholders = opts.includePlaceholders ? "1" : "0";
    const footnotes = opts.includeFootnotes ? "1" : "0";
    return (
      `/api/papers/${paperId}/export?format=${encodeURIComponent(format)}` +
      `&mode=${encodeURIComponent(mode)}` +
      `&include_placeholders=${placeholders}` +
      `&include_footnotes=${footnotes}`
    );
  },
};
