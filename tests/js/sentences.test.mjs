/**
 * Executable zero-dependency ES2022 unit tests for academic prose sentence
 * segmentation, sentence counting parity, coaching boundary triggers, and meter labels.
 */

import test from "node:test";
import assert from "node:assert/strict";

import {
  splitAcademicSentences,
  countAcademicSentences,
  isBoundaryTrigger,
  formatSentenceMeter,
} from "../../gloss/static/js/sentences.js";

function assertSentenceParity(text, expectedSentences) {
  const actual = splitAcademicSentences(text);
  assert.deepEqual(actual, expectedSentences);
  assert.equal(countAcademicSentences(text), expectedSentences.length);
}

test("empty, nullish, whitespace, and punctuation-only inputs yield zero sentences", () => {
  assertSentenceParity("", []);
  assertSentenceParity("   \n\t  ", []);
  assertSentenceParity(null, []);
  assertSentenceParity(undefined, []);
  assertSentenceParity("...", []);
  assertSentenceParity("\u2026", []);
  assertSentenceParity("--- () []", []);
});

test("scholarly abbreviations and parenthetical citations do not split falsely", () => {
  const quine =
    "W. V. O. Quine (1948, pp. 21-23) argues that ontological commitment tracks " +
    "bound variables, e.g. in physical theory (cf. Earman et al. 1989, sec. 2.1, p. 175).";
  assertSentenceParity(quine, [quine]);

  assertSentenceParity(
    "Earman et al. (1987) argue that spacetime is not bare.",
    ["Earman et al. (1987) argue that spacetime is not bare."]
  );
  assertSentenceParity("See ibid. (p. 52) for details.", [
    "See ibid. (p. 52) for details.",
  ]);
  assertSentenceParity("Points, regions, etc. (see sec. 2) are excluded.", [
    "Points, regions, etc. (see sec. 2) are excluded.",
  ]);
  assertSentenceParity("Points, regions, etc. [see sec. 2] are excluded.", [
    "Points, regions, etc. [see sec. 2] are excluded.",
  ]);

  assertSentenceParity("We follow Earman et al. However, Maudlin disagrees.", [
    "We follow Earman et al.",
    "However, Maudlin disagrees.",
  ]);
  assertSentenceParity("See ibid. Therefore substantivalism fails.", [
    "See ibid.",
    "Therefore substantivalism fails.",
  ]);
});

test("chained and single author initials stay intact while single-letter variables split", () => {
  const maudlin =
    "T. Maudlin (1988, p. 86) rejects manifold substantivalism, i.e. bare point haecceitism. " +
    "Following D. H. Mellor and J. M. E. McTaggart, cf. ch. 3, he treats geometric relations " +
    "as essential (ibid., pp. 88-90). " +
    "Consider point P. It cannot exist without metric tensor g.";
  assertSentenceParity(maudlin, [
    "T. Maudlin (1988, p. 86) rejects manifold substantivalism, i.e. bare point haecceitism.",
    "Following D. H. Mellor and J. M. E. McTaggart, cf. ch. 3, he treats geometric relations as essential (ibid., pp. 88-90).",
    "Consider point P.",
    "It cannot exist without metric tensor g.",
  ]);

  assertSentenceParity("Arguments by T. Maudlin refute bare points.", [
    "Arguments by T. Maudlin refute bare points.",
  ]);
  assertSentenceParity("Compare ed. J. Earman on determinism.", [
    "Compare ed. J. Earman on determinism.",
  ]);
});

test("decimals and section numbers stay intact while sentence-ending dotted numbers split", () => {
  assertSentenceParity(
    "In sec. 2.1.4, curvature shifts by 0.05 radians across region H.",
    ["In sec. 2.1.4, curvature shifts by 0.05 radians across region H."]
  );

  assertSentenceParity("See sec. 2.1. Substantivalism fails.", [
    "See sec. 2.1.",
    "Substantivalism fails.",
  ]);
  assertSentenceParity("We prove this in 2.1. Maudlin rejects it.", [
    "We prove this in 2.1.",
    "Maudlin rejects it.",
  ]);
  assertSentenceParity(
    "Curvature shifts by 0.05. Einstein noticed this immediately.",
    ["Curvature shifts by 0.05.", "Einstein noticed this immediately."]
  );
  assertSentenceParity("See sec. 2.1.4. Earman replies in ch. 3.", [
    "See sec. 2.1.4.",
    "Earman replies in ch. 3.",
  ]);
  assertSentenceParity("(See sec. 2.1.) Maudlin rejects it.", [
    "(See sec. 2.1.)",
    "Maudlin rejects it.",
  ]);
  assertSentenceParity("We proved this (see sec. 2.1.). Maudlin rejects it.", [
    "We proved this (see sec. 2.1.)",
    "Maudlin rejects it.",
  ]);
});

test("multi-dot degrees and quoted initialisms handle mid-sentence and terminal boundaries", () => {
  assertSentenceParity("Earman got his Ph.D. from Princeton.", [
    "Earman got his Ph.D. from Princeton.",
  ]);
  assertSentenceParity("She earned a D.Phil. at Oxford.", [
    "She earned a D.Phil. at Oxford.",
  ]);
  assertSentenceParity("See U.S.A. today.", ["See U.S.A. today."]);
  assertSentenceParity("See U.S.A. Supreme Court rulings.", [
    "See U.S.A. Supreme Court rulings.",
  ]);
  assertSentenceParity("J.L.A. Garcia defends virtue ethics.", [
    "J.L.A. Garcia defends virtue ethics.",
  ]);

  assertSentenceParity("She earned a D.Phil. However, she pursued physics.", [
    "She earned a D.Phil.",
    "However, she pursued physics.",
  ]);
  assertSentenceParity(
    "He left the U.S.A. It changed his philosophical outlook.",
    ["He left the U.S.A.", "It changed his philosophical outlook."]
  );
  assertSentenceParity('He moved to the "U.S." Maudlin disagrees.', [
    'He moved to the "U.S."',
    "Maudlin disagrees.",
  ]);
  assertSentenceParity('He moved to the "U.S.A." Maudlin disagrees.', [
    'He moved to the "U.S.A."',
    "Maudlin disagrees.",
  ]);
  assertSentenceParity('He earned a "Ph.D." Maudlin earned one too.', [
    'He earned a "Ph.D."',
    "Maudlin earned one too.",
  ]);
  assertSentenceParity('He praised the "U.S." constitution.', [
    'He praised the "U.S." constitution.',
  ]);
});

test("ambiguous scholarly words split at sentence ends but suppress genuine citations", () => {
  // Ordinary sentence-ending words that share spellings with scholarly abbreviations
  assertSentenceParity(
    "The answer is no. Therefore we reject substantivalism.",
    ["The answer is no.", "Therefore we reject substantivalism."]
  );
  assertSentenceParity("The answer is no. Maudlin rejects substantivalism.", [
    "The answer is no.",
    "Maudlin rejects substantivalism.",
  ]);
  assertSentenceParity("The answer is no. I reject substantivalism.", [
    "The answer is no.",
    "I reject substantivalism.",
  ]);
  assertSentenceParity(
    "Can bare points persist? No. Metric relations individuate them.",
    [
      "Can bare points persist?",
      "No.",
      "Metric relations individuate them.",
    ]
  );
  assertSentenceParity('He says "No." Then he leaves.', [
    'He says "No."',
    "Then he leaves.",
  ]);
  assertSentenceParity(
    "Consider the debate between relationism and substantivalism in art. We turn next to physics.",
    [
      "Consider the debate between relationism and substantivalism in art.",
      "We turn next to physics.",
    ]
  );
  assertSentenceParity("The pulse lasted 15 ms. Metric detectors recorded it.", [
    "The pulse lasted 15 ms.",
    "Metric detectors recorded it.",
  ]);
  assertSentenceParity("Consult the Oxford ms. It omits the corollary.", [
    "Consult the Oxford ms.",
    "It omits the corollary.",
  ]);
  assertSentenceParity(
    "Their arguments remain on a par. Next we compare modal costs.",
    ["Their arguments remain on a par.", "Next we compare modal costs."]
  );
  assertSentenceParity("He built an app. A user tested it.", [
    "He built an app.",
    "A user tested it.",
  ]);
  assertSentenceParity(
    "Suppose M contains a point p. It bears metric g essentially.",
    ["Suppose M contains a point p.", "It bears metric g essentially."]
  );
  assertSentenceParity(
    "See Kant's First Critique, Kemp Smith trans. However, Guyer and Wood disagree.",
    [
      "See Kant's First Critique, Kemp Smith trans.",
      "However, Guyer and Wood disagree.",
    ]
  );

  // Genuine bibliographic locators, editorial abbreviations, titles, and case citations
  assertSentenceParity(
    "See Journal of Philosophy, Vol. 84, No. 10, pp. 515-525.",
    ["See Journal of Philosophy, Vol. 84, No. 10, pp. 515-525."]
  );
  assertSentenceParity(
    "Under Art. IV, sec. 2, par. 3, and app. B, compare fig. 1 and ms. 14.",
    ["Under Art. IV, sec. 2, par. 3, and app. B, compare fig. 1 and ms. 14."]
  );
  assertSentenceParity(
    "See App. A for the derivation and Bk. I, Ch. II of Principia.",
    ["See App. A for the derivation and Bk. I, Ch. II of Principia."]
  );
  assertSentenceParity(
    "Ms. Anscombe (1957, p. 12) and St. Augustine analyze intention, cf. Clarke v. Leibniz.",
    [
      "Ms. Anscombe (1957, p. 12) and St. Augustine analyze intention, cf. Clarke v. Leibniz.",
    ]
  );
  assertSentenceParity(
    "See Kant's Critique, trans. N. Kemp Smith, 2nd rev. ed., p. 45.",
    ["See Kant's Critique, trans. N. Kemp Smith, 2nd rev. ed., p. 45."]
  );
});

test("embedded quoted questions, ellipses, and trailing unpunctuated clauses segment cleanly", () => {
  const prose =
    '"Is spacetime a bare manifold?" asks Earman (1989, p. 175). ' +
    "Substantivalists who deny Leibniz Equivalence face indeterminism. " +
    "Yet metric essentialism incurs a steep modal price";
  assertSentenceParity(prose, [
    '"Is spacetime a bare manifold?" asks Earman (1989, p. 175).',
    "Substantivalists who deny Leibniz Equivalence face indeterminism.",
    "Yet metric essentialism incurs a steep modal price",
  ]);

  assertSentenceParity('"Impossible!" replies Clarke, yet Leibniz persists.', [
    '"Impossible!" replies Clarke, yet Leibniz persists.',
  ]);
  assertSentenceParity(
    'Earman asks, "Does determinism fail?" Maudlin answers negatively.',
    ['Earman asks, "Does determinism fail?"', "Maudlin answers negatively."]
  );
  assertSentenceParity("Spacetime is ... relational in this limit.", [
    "Spacetime is ... relational in this limit.",
  ]);
  assertSentenceParity("Spacetime is bare... Maudlin disagrees.", [
    "Spacetime is bare...",
    "Maudlin disagrees.",
  ]);
});

test("Unicode initials, ordinals, superscripts, App. A., and quoted single-letter boundaries match Python parity", () => {
  assertSentenceParity("This appeared on May 1st. Next came Clarke's reply.", [
    "This appeared on May 1st.",
    "Next came Clarke's reply.",
  ]);
  assertSentenceParity("\u00c9. Cartan developed torsion geometry.", [
    "\u00c9. Cartan developed torsion geometry.",
  ]);
  assertSentenceParity("St. \u00c9tienne wrote widely.", [
    "St. \u00c9tienne wrote widely.",
  ]);
  assertSentenceParity("\u03bf\u1f50\u03c3\u03af\u03b1.", [
    "\u03bf\u1f50\u03c3\u03af\u03b1.",
  ]);
  assertSentenceParity("Spacetime is curved.\u00b2 Einstein agreed.", [
    "Spacetime is curved.",
    "\u00b2 Einstein agreed.",
  ]);
  assertSentenceParity("(See M.) Maudlin disagrees.", [
    "(See M.)",
    "Maudlin disagrees.",
  ]);
  assertSentenceParity('He named the region "A." W. V. O. Quine disagreed.', [
    'He named the region "A."',
    "W. V. O. Quine disagreed.",
  ]);
  assertSentenceParity("See App. A.", ["See App. A."]);
  assertSentenceParity("See App. A. However, the proof omits torsion.", [
    "See App. A.",
    "However, the proof omits torsion.",
  ]);
});

test("isBoundaryTrigger detects boundary punctuation and suppresses delete/undo/redo events", () => {
  for (const mark of [".", "?", "!", ";", ":", "\u2014"]) {
    assert.equal(
      isBoundaryTrigger(mark, `Substantivalism fails${mark}`, 22, "insertText"),
      true,
      `Expected ${mark} to trigger boundary`
    );
  }

  // Pasted clause containing terminal punctuation triggers immediately
  assert.equal(
    isBoundaryTrigger(
      "Substantivalism fails.",
      "Substantivalism fails.",
      22,
      "insertFromPaste"
    ),
    true
  );

  // Non-boundary characters never trigger, even if preceding character was a period
  for (const ch of ["a", " ", ",", "-", "\u2013", '"', ")"]) {
    assert.equal(
      isBoundaryTrigger(ch, `Done.${ch}`, 6, "insertText"),
      false,
      `Expected '${ch}' not to trigger boundary`
    );
  }

  // Fallback inspection via cursorOffset when insertedData is empty/null on insert* events
  assert.equal(
    isBoundaryTrigger(null, "Metric relations hold;", 22, "insertCompositionText"),
    true
  );
  assert.equal(
    isBoundaryTrigger("", "Metric relations hold", 21, "insertCompositionText"),
    false
  );
  assert.equal(
    isBoundaryTrigger("", "Metric relations hold.", 0, "insertText"),
    false
  );
  assert.equal(isBoundaryTrigger("", "Metric relations hold.", 22, ""), false);

  // Deletions and undo/redo history operations must always be suppressed
  for (const suppressedType of [
    "deleteContentBackward",
    "deleteContentForward",
    "deleteWordBackward",
    "deleteByCut",
    "historyUndo",
    "historyRedo",
  ]) {
    assert.equal(
      isBoundaryTrigger(".", "Substantivalism fails.", 22, suppressedType),
      false,
      `Expected ${suppressedType} to suppress boundary trigger`
    );
    assert.equal(
      isBoundaryTrigger(null, "Substantivalism fails.", 22, suppressedType),
      false,
      `Expected ${suppressedType} with null data to suppress boundary trigger`
    );
  }
});

test("formatSentenceMeter returns exact labels and budget CSS classes", () => {
  assert.deepEqual(formatSentenceMeter(0), {
    label: "0 / 1\u20133 sentences",
    cssClass: "budget-empty",
  });
  assert.deepEqual(formatSentenceMeter(1), {
    label: "1 sentence (1\u20133 target)",
    cssClass: "budget-ok",
  });
  assert.deepEqual(formatSentenceMeter(2), {
    label: "2 sentences (1\u20133 target)",
    cssClass: "budget-ok",
  });
  assert.deepEqual(formatSentenceMeter(3), {
    label: "3 sentences (1\u20133 target)",
    cssClass: "budget-ok",
  });
  assert.deepEqual(formatSentenceMeter(4), {
    label: "4 sentences (over 1\u20133 target)",
    cssClass: "budget-over",
  });
  assert.deepEqual(formatSentenceMeter(6), {
    label: "6 sentences (over 1\u20133 target)",
    cssClass: "budget-over",
  });
});
