/**
 * Executable zero-dependency ES2022 unit tests for reactive paper state,
 * paragraph job rollups, tallies, readiness filters, quote extraction,
 * companion-pane transitions, and autosave generation cancellation.
 */

import test from "node:test";
import assert from "node:assert/strict";

import {
  state,
  setCompanionMode,
  setPinnedReadingId,
  resolvePinnedReading,
  syncPinnedReading,
  pinReadingInState,
  findPartInPaper,
  getOrderedPartRefs,
  extractDirectQuotes,
  matchesReadinessFilter,
  computeReadinessCounts,
  computeParagraphJobRollup,
  updateParagraphRollupInState,
  replacePartInState,
  recomputePaperTallies,
  nextCoachSeqForPart,
  hasPendingAutosaves,
  scheduleAutosave,
  cancelAutosaveTimer,
  flushAutosaveKeys,
  flushPendingAutosaves,
  discardPendingAutosaves,
  clearAllCoachTimers,
  listPaperScopes,
} from "../../gloss/static/js/state.js";

function resetClientState() {
  discardPendingAutosaves();
  clearAllCoachTimers();
  state.autosaveInFlight.clear();
  state.papers = [];
  state.currentPaper = null;
  state.viewMode = "outline";
  state.companionMode = "manuscript";
  state.pinnedReadingId = null;
  state.readinessFilter = "all";
  state.focusedPartId = null;
  state.partCoachSeq.clear();
}

test("cancelling all coaching releases loading markers along with the streams", () => {
  const controller = new AbortController();
  state.partCoachAbort.set(7, controller);
  state.partCoachLoading.add(7);
  state.partCoachStream.set(7, { mode: "stream" });
  clearAllCoachTimers();
  assert.equal(controller.signal.aborted, true);
  assert.equal(state.partCoachAbort.size, 0);
  assert.equal(state.partCoachStream.size, 0);
  assert.equal(state.partCoachLoading.size, 0);
});

function sleep(ms) {
  return new Promise((resolve) => {
    globalThis.setTimeout(resolve, ms);
  });
}

function makeSamplePaper() {
  return {
    id: 10,
    title: "Against Bare Manifold Points",
    readings: [
      { id: 501, doc_title: "Earman 1989", locator: "p. 175", content_text: "Alpha" },
      { id: 502, doc_title: "Maudlin 1988", locator: "pp. 86-90", content_text: "Beta" },
    ],
    sections: [
      {
        id: 20,
        title: "The Hole Argument",
        paragraphs: [
          {
            id: 30,
            job: "Formulate the hole diffeomorphism and indeterminism threat.",
            rollup_feedback: { summary: "Needs closing link to determinism." },
            rollup_stale: false,
            parts: [
              {
                id: 101,
                job: "Introduce active hole diffeomorphism d on manifold M.",
                draft_text: "Let d be a smooth hole diffeomorphism on M.",
                sentence_count: 1,
                accuracy_status: "green",
                coach_seq: 2,
                coach_feedback: { job_state: "satisfied" },
              },
              {
                id: 102,
                job: "Derive apparent failure of determinism for bare points.",
                draft_text:
                  "Models M and d*M agree outside H. They assign distinct fields inside H. Physics fails to pick one. Indeterminism follows.",
                sentence_count: 4,
                accuracy_status: "yellow",
                coach_seq: 1,
                coach_feedback: {
                  job_state: "partial",
                  what_else_to_write: ["State Leibniz Equivalence explicitly."],
                },
              },
            ],
          },
        ],
      },
      {
        id: 21,
        title: "Metric Essentialism",
        paragraphs: [
          {
            id: 31,
            job: "Evaluate Maudlin's modal response.",
            rollup_feedback: null,
            rollup_stale: false,
            parts: [
              {
                id: 103,
                job: "State essentiality of metric relations.",
                draft_text: "Points bear metric tensor g essentially.",
                sentence_count: 1,
                accuracy_status: "red",
                coach_seq: 0,
                coach_feedback: null,
              },
              {
                id: 104,
                job: "Assess modal cost against counterfactual curvature.",
                draft_text: "   ",
                sentence_count: 0,
                accuracy_status: "ungraded",
                coach_seq: 0,
                coach_feedback: null,
              },
            ],
          },
        ],
      },
    ],
  };
}

test("computeParagraphJobRollup handles empty, not_started, partial, satisfied, and over-budget buckets", () => {
  const emptyRollup = computeParagraphJobRollup([]);
  assert.equal(emptyRollup.status, "not_started");
  assert.equal(emptyRollup.rollup_state, "not_started");
  assert.equal(emptyRollup.total_parts, 0);
  assert.equal(emptyRollup.next_part_id, null);
  assert.equal(emptyRollup.summary, "No parts yet.");
  assert.deepEqual(emptyRollup.remaining_items, []);
  assert.deepEqual(computeParagraphJobRollup(null).total_parts, 0);

  // All parts empty/whitespace -> not_started
  const notStarted = computeParagraphJobRollup([
    { id: 1, job: "State premise one.", draft_text: "", sentence_count: 0 },
    { id: 2, job: "   ", draft_text: " \n\t ", sentence_count: 0 },
  ]);
  assert.equal(notStarted.status, "not_started");
  assert.equal(notStarted.not_started_parts, 2);
  assert.equal(notStarted.drafted_parts, 0);
  assert.equal(notStarted.next_part_id, 1);
  assert.equal(notStarted.summary, "0/2 parts drafted.");
  assert.deepEqual(notStarted.remaining_items, [
    "State premise one.",
    "Part 2 needs prose",
  ]);

  // Mixed satisfied + partial (over-budget) + uncoached + not_started, plus >4 remaining cap
  const mixed = computeParagraphJobRollup([
    {
      id: 11,
      job: "Job 1",
      draft_text: "Done.",
      sentence_count: 1,
      accuracy_status: "green",
      coach_feedback: { job_state: "  SATISFIED " },
    },
    {
      id: 12,
      job: "Job 2",
      draft_text: "S1. S2. S3. S4.",
      sentence_count: 4,
      accuracy_status: "yellow",
      coach_feedback: {
        job_state: "partial",
        missing_next: ["", "  Add modal bridge. "],
      },
    },
    {
      id: 13,
      job: "Job 3",
      draft_text: "Uncoached prose.",
      sentence_count: 1,
      accuracy_status: "red",
      coach_feedback: null,
    },
    {
      id: 14,
      job: "Job 4",
      draft_text: "",
      sentence_count: 0,
      accuracy_status: "unexpected_status",
      coach_feedback: null,
    },
    {
      id: 15,
      job: "Job 5",
      draft_text: "",
      sentence_count: 0,
    },
    {
      id: 16,
      job: "Job 6",
      draft_text: "",
      sentence_count: 0,
    },
  ]);

  assert.equal(mixed.status, "partial");
  assert.equal(mixed.total_parts, 6);
  assert.equal(mixed.drafted_parts, 3);
  assert.equal(mixed.coached_parts, 2);
  assert.equal(mixed.satisfied_parts, 1);
  assert.equal(mixed.partial_parts, 1);
  assert.equal(mixed.uncoached_parts, 1);
  assert.equal(mixed.not_started_parts, 3);
  assert.equal(mixed.over_budget_parts, 1);
  assert.equal(mixed.total_sentences, 6);
  assert.equal(mixed.completion_pct, 17);
  assert.equal(mixed.drafted_pct, 50);
  assert.equal(mixed.coverage_ratio, 0.1667);
  assert.deepEqual(mixed.accuracy_counts, {
    green: 1,
    yellow: 1,
    red: 1,
    ungraded: 3,
  });
  assert.equal(mixed.next_part_id, 12);
  assert.equal(mixed.remaining_items.length, 4);
  assert.deepEqual(mixed.remaining_items, [
    "Add modal bridge.",
    "Job 3",
    "Job 4",
    "Job 5",
  ]);
  assert.deepEqual(mixed.remaining_gaps, mixed.remaining_items);
  assert.notEqual(mixed.remaining_gaps, mixed.remaining_items);
  assert.equal(
    mixed.summary,
    "1/6 parts satisfied \u00b7 3/6 drafted \u00b7 1 over 3-sentence budget"
  );

  // All parts satisfied (including 3 sentences within budget vs 4 over budget)
  const allSatisfied = computeParagraphJobRollup([
    {
      id: 21,
      job: "P1",
      draft_text: "A. B. C.",
      sentence_count: 3,
      accuracy_status: "green",
      coach_feedback: { job_state: "satisfied" },
    },
    {
      id: 22,
      job: "P2",
      draft_text: "D.",
      sentence_count: 1,
      accuracy_status: "green",
      coach_feedback: { job_state: "satisfied" },
    },
  ]);
  assert.equal(allSatisfied.status, "satisfied");
  assert.equal(allSatisfied.over_budget_parts, 0);
  assert.equal(allSatisfied.completion_pct, 100);
  assert.equal(allSatisfied.coverage_ratio, 1);
  assert.equal(allSatisfied.next_part_id, null);
  assert.deepEqual(allSatisfied.remaining_items, []);
  assert.equal(allSatisfied.summary, "All 2 parts satisfy their jobs.");

  const satisfiedOverBudget = computeParagraphJobRollup([
    {
      id: 23,
      job: "P1",
      draft_text: "A. B. C. D.",
      sentence_count: 4,
      coach_feedback: { job_state: "satisfied" },
    },
  ]);
  assert.equal(satisfiedOverBudget.status, "satisfied");
  assert.equal(satisfiedOverBudget.over_budget_parts, 1);
  assert.equal(
    satisfiedOverBudget.summary,
    "All 1 parts satisfy their jobs. \u00b7 1 over 3-sentence budget"
  );
});

test("computeParagraphJobRollup handles legacy complete_for_job and stale coach feedback buckets", () => {
  // Legacy complete_for_job booleans across empty vs drafted parts
  const legacy = computeParagraphJobRollup([
    {
      id: 1,
      job: "Satisfied legacy",
      draft_text: "Substantivalism fails.",
      sentence_count: 1,
      coach_feedback: { complete_for_job: true },
    },
    {
      id: 2,
      job: "Partial legacy",
      draft_text: "Consider manifold M.",
      sentence_count: 1,
      coach_feedback: { job_state: "   ", complete_for_job: false },
    },
    {
      id: 3,
      job: "Empty legacy false",
      draft_text: "   ",
      sentence_count: 0,
      coach_feedback: { complete_for_job: false },
    },
  ]);
  assert.equal(legacy.satisfied_parts, 1);
  assert.equal(legacy.partial_parts, 1);
  assert.equal(legacy.not_started_parts, 1);
  assert.equal(legacy.uncoached_parts, 0);
  assert.equal(legacy.status, "partial");

  // Stale coach_feedback left on a cleared draft must bucket as not_started, never satisfied
  const staleCleared = computeParagraphJobRollup([
    {
      id: 4,
      job: "Cleared after coaching",
      draft_text: "   ",
      sentence_count: 0,
      coach_feedback: { job_state: "satisfied", complete_for_job: true },
    },
  ]);
  assert.equal(staleCleared.status, "not_started");
  assert.equal(staleCleared.satisfied_parts, 0);
  assert.equal(staleCleared.not_started_parts, 1);
  assert.equal(staleCleared.coached_parts, 1);
  assert.equal(staleCleared.next_part_id, 4);

  // Drafted part with unrecognized stale job_state falls back to uncoached bucket
  const staleUnknownState = computeParagraphJobRollup([
    {
      id: 5,
      job: "Stale state label",
      draft_text: "Drafted sentence.",
      sentence_count: 1,
      coach_feedback: { job_state: "obsolete_bucket" },
    },
  ]);
  assert.equal(staleUnknownState.status, "partial");
  assert.equal(staleUnknownState.uncoached_parts, 1);
  assert.equal(staleUnknownState.satisfied_parts, 0);
  assert.equal(staleUnknownState.partial_parts, 0);
});

test("replacePartInState, recomputePaperTallies, and updateParagraphRollupInState maintain consistency", () => {
  resetClientState();
  state.currentPaper = makeSamplePaper();

  recomputePaperTallies();
  assert.equal(state.currentPaper.part_count, 4);
  assert.equal(state.currentPaper.drafted_part_count, 3);
  assert.equal(state.currentPaper.over_budget_part_count, 1);
  assert.deepEqual(state.currentPaper.accuracy_counts, {
    ungraded: 1,
    green: 1,
    yellow: 1,
    red: 1,
  });

  // Client-side rollup update flips rollup_stale=true iff rollup_feedback is present
  const localRollup30 = updateParagraphRollupInState(30);
  assert.equal(localRollup30.status, "partial");
  assert.equal(state.currentPaper.sections[0].paragraphs[0].rollup_stale, true);

  const localRollup31 = updateParagraphRollupInState(31);
  assert.equal(localRollup31.status, "partial");
  assert.equal(state.currentPaper.sections[1].paragraphs[0].rollup_stale, false);

  // Server-provided rollup installs directly without marking fresh rollup_feedback stale
  state.currentPaper.sections[0].paragraphs[0].rollup_stale = false;
  const serverRollup = { status: "partial", summary: "Server rollup" };
  assert.deepEqual(updateParagraphRollupInState(30, serverRollup), serverRollup);
  assert.equal(state.currentPaper.sections[0].paragraphs[0].rollup_stale, false);
  assert.equal(updateParagraphRollupInState(9999), null);

  // replacePartInState merges part fields, advances partCoachSeq monotonically, recomputes rollup & tallies
  replacePartInState({
    id: 102,
    draft_text: "Models M and d*M are Leibniz-equivalent.",
    sentence_count: 1,
    accuracy_status: "green",
    coach_seq: 5,
    coach_feedback: { job_state: "satisfied" },
  });

  const para30 = state.currentPaper.sections[0].paragraphs[0];
  assert.equal(para30.parts[1].job, "Derive apparent failure of determinism for bare points.");
  assert.equal(para30.job_rollup.status, "satisfied");
  assert.equal(para30.rollup.status, "satisfied");
  assert.equal(state.partCoachSeq.get(102), 5);
  assert.equal(state.currentPaper.over_budget_part_count, 0);
  assert.deepEqual(state.currentPaper.accuracy_counts, {
    ungraded: 1,
    green: 2,
    yellow: 0,
    red: 1,
  });

  // Lower coach_seq on an out-of-order payload must not regress partCoachSeq
  replacePartInState({ id: 102, coach_seq: 3 });
  assert.equal(state.partCoachSeq.get(102), 5);
  resetClientState();
});

test("findPartInPaper, getOrderedPartRefs, readiness filters/counts, scopes, and nextCoachSeqForPart work", () => {
  resetClientState();
  const paper = makeSamplePaper();

  const ordered = getOrderedPartRefs(paper);
  assert.deepEqual(
    ordered.map((r) => ({ id: r.part.id, code: r.code })),
    [
      { id: 101, code: "1.1.1" },
      { id: 102, code: "1.1.2" },
      { id: 103, code: "2.1.1" },
      { id: 104, code: "2.1.2" },
    ]
  );
  assert.deepEqual(getOrderedPartRefs(null), []);

  const found = findPartInPaper(paper, 103);
  assert.ok(found);
  assert.equal(found.code, "2.1.1");
  assert.equal(found.section.id, 21);
  assert.equal(found.paragraph.id, 31);
  assert.equal(found.sIdx, 1);
  assert.equal(found.pIdx, 0);
  assert.equal(found.ptIdx, 0);
  assert.equal(findPartInPaper(paper, 999), null);
  assert.equal(findPartInPaper(null, 101), null);

  // Readiness filter matching & paper-wide counts
  assert.equal(matchesReadinessFilter(null, "all"), false);
  assert.equal(matchesReadinessFilter(ordered[0].part, "all"), true);
  assert.equal(matchesReadinessFilter(ordered[0].part, "green"), true);
  assert.equal(matchesReadinessFilter(ordered[0].part, "red"), false);
  assert.equal(matchesReadinessFilter(ordered[1].part, "over_budget"), true);
  assert.equal(matchesReadinessFilter(ordered[0].part, "over_budget"), false);
  assert.equal(matchesReadinessFilter({ sentence_count: 2 }, "ungraded"), true);

  assert.deepEqual(computeReadinessCounts(paper), {
    all: 4,
    red: 1,
    yellow: 1,
    green: 1,
    ungraded: 1,
    over_budget: 1,
  });
  assert.deepEqual(computeReadinessCounts(null), {
    all: 0,
    red: 0,
    yellow: 0,
    green: 0,
    ungraded: 0,
    over_budget: 0,
  });

  // Hierarchical scope listing
  const scopes = listPaperScopes(paper);
  assert.equal(scopes.length, 9);
  assert.deepEqual(scopes[0], {
    scope_type: "paper",
    scope_id: 10,
    label: "Whole Paper: Against Bare Manifold Points",
  });
  assert.equal(scopes[1].scope_type, "section");
  assert.equal(scopes[2].scope_type, "paragraph");
  assert.equal(scopes[3].scope_type, "part");
  assert.match(scopes[3].label, /Part 1\.1\.1:/);
  assert.deepEqual(listPaperScopes(null), []);

  // Monotonic per-part coaching sequence generator
  assert.equal(nextCoachSeqForPart(101), 1);
  assert.equal(nextCoachSeqForPart(101), 2);
  assert.equal(nextCoachSeqForPart(101, 10), 11);
  assert.equal(nextCoachSeqForPart(101, 4), 12);
  assert.equal(nextCoachSeqForPart(102, 0), 1);
  resetClientState();
});

test("extractDirectQuotes normalizes straight and curly quotes, deduplicates, and enforces minLength", () => {
  assert.deepEqual(extractDirectQuotes(""), []);
  assert.deepEqual(extractDirectQuotes(null), []);

  const draft =
    'Earman dismisses "hole" talk, writing that ' +
    '"Diffeomorphic   models\nrepresent the same physical situation" ' +
    "and repeating \u201cDiffeomorphic models represent the same physical situation\u201d " +
    "before concluding \u201cDeterminism should fail only for a reason of empirical physics\u201d.";

  assert.deepEqual(extractDirectQuotes(draft), [
    "Diffeomorphic models represent the same physical situation",
    "Determinism should fail only for a reason of empirical physics",
  ]);

  // Custom shorter minLength includes short direct quotes in document order
  assert.deepEqual(extractDirectQuotes(draft, 4), [
    "hole",
    "Diffeomorphic models represent the same physical situation",
    "Determinism should fail only for a reason of empirical physics",
  ]);
});

test("companion-mode and pinned-reading state transitions validate IDs and fall back safely", () => {
  resetClientState();
  const paper = makeSamplePaper();
  state.currentPaper = paper;

  assert.equal(setCompanionMode("reading"), "reading");
  assert.equal(state.companionMode, "reading");
  assert.equal(setCompanionMode("unknown"), "manuscript");
  assert.equal(state.companionMode, "manuscript");

  assert.equal(setPinnedReadingId("502"), 502);
  assert.equal(resolvePinnedReading(paper).id, 502);

  // Invalid or non-positive IDs clear pinnedReadingId and fall back to first attached reading
  for (const bad of [null, undefined, "", 0, -5, 3.14, "abc"]) {
    assert.equal(setPinnedReadingId(bad), null);
  }
  assert.equal(resolvePinnedReading(paper).id, 501);

  // Stale reading ID falls back to first attached reading on syncPinnedReading
  state.pinnedReadingId = 9999;
  const synced = syncPinnedReading(paper);
  assert.equal(synced.id, 501);
  assert.equal(state.pinnedReadingId, 501);

  // Paper with no readings resolves and syncs to null
  assert.equal(syncPinnedReading({ id: 11, readings: [] }), null);
  assert.equal(state.pinnedReadingId, null);

  // pinReadingInState optionally switches companionMode to reading
  state.companionMode = "manuscript";
  assert.deepEqual(pinReadingInState(502, { switchToReading: false }), {
    companionMode: "manuscript",
    pinnedReadingId: 502,
  });
  assert.deepEqual(pinReadingInState(501), {
    companionMode: "reading",
    pinnedReadingId: 501,
  });
  resetClientState();
});

test("autosave queue coalesces, flushes, cancels, and discardPendingAutosaves blocks stale saves", async () => {
  resetClientState();
  try {
    const executed = [];

    // 1. Debounce replacement on identical key + cancelAutosaveTimer on another key
    scheduleAutosave("part:101", async () => {
      executed.push("stale-101");
    }, 20);
    scheduleAutosave("part:101", async () => {
      executed.push("fresh-101");
    }, 20);
    scheduleAutosave("part:102", async () => {
      executed.push("cancelled-102");
    }, 20);
    assert.equal(hasPendingAutosaves(), true);

    cancelAutosaveTimer("part:102");
    await sleep(45);
    assert.deepEqual(executed, ["fresh-101"]);
    assert.equal(hasPendingAutosaves(), false);

    // 2. flushAutosaveKeys flushes only targeted keys immediately
    scheduleAutosave("part:201", async () => {
      executed.push("flushed-201");
    }, 5000);
    scheduleAutosave("part:202", async () => {
      executed.push("queued-202");
    }, 5000);
    await flushAutosaveKeys(["part:201"]);
    assert.deepEqual(executed, ["fresh-101", "flushed-201"]);
    assert.equal(hasPendingAutosaves(), true);

    // 3. discardPendingAutosaves increments generation and prevents queued timers from ever running
    const genBefore = state.autosaveGeneration;
    scheduleAutosave("part:203", async () => {
      executed.push("discarded-203");
    }, 15);
    discardPendingAutosaves();
    assert.equal(state.autosaveGeneration, genBefore + 1);
    assert.equal(state.autosaveTimers.size, 0);
    await sleep(40);
    assert.deepEqual(executed, ["fresh-101", "flushed-201"]);

    // 4. Generation check also blocks tasks chained behind an in-flight request when discarded mid-flight
    let releaseInFlight;
    const gate = new Promise((resolve) => {
      releaseInFlight = resolve;
    });
    scheduleAutosave("part:301", async () => {
      executed.push("inflight-start-301");
      await gate;
      executed.push("inflight-end-301");
    }, 5000);
    const firstFlush = flushAutosaveKeys("part:301");
    await sleep(10);

    // Queue a second save for the same key and trigger its launch behind `prior`, then discard generation
    scheduleAutosave("part:301", async () => {
      executed.push("stale-chained-301");
    }, 5);
    await sleep(15);
    discardPendingAutosaves();

    releaseInFlight();
    await firstFlush;
    await sleep(15);
    assert.equal(executed.includes("stale-chained-301"), false);

    // 5. Fresh autosaves in the new generation and rejected saves settle cleanly in headless Node
    scheduleAutosave("part:401", async () => {
      executed.push("post-discard-401");
    }, 5000);
    scheduleAutosave("part:402", async () => {
      throw new Error("simulated network failure");
    }, 5000);
    await flushPendingAutosaves();
    assert.equal(executed.includes("post-discard-401"), true);
    assert.equal(hasPendingAutosaves(), false);
  } finally {
    resetClientState();
  }
});
