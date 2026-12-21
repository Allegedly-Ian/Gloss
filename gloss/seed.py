"""Built-in scholarly philosophy demo outline seeded on first boot or on user request."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .db import Database

SAMPLE_PAPER_TREE: dict[str, Any] = {
    "title": "The Hole Argument, Manifold Substantivalism, and Metric Essentialism",
    "author": "A. Scholar",
    "thesis": (
        "While the Einstein-Earman-Norton hole argument refutes naive manifold substantivalism "
        "by exposing radical diffeomorphic underdetermination in general relativity, metric "
        "essentialism rescues substantival spacetime only at the cost of collapsing spacetime "
        "points into structural nexus-roles."
    ),
    "sections": [
        {
            "title": "1. General Covariance and the Hole Construction",
            "job": (
                "Reconstruct the modern Einstein-Earman-Norton hole argument so that "
                "substantivalism's commitment to haecceitistic spacetime points—rather than "
                "general covariance alone—is isolated as the source of physical indeterminism."
            ),
            "paragraphs": [
                {
                    "job": (
                        "Define manifold substantivalism in general relativity and introduce "
                        "hole diffeomorphisms on a bare differentiable manifold M."
                    ),
                    "parts": [
                        {
                            "job": (
                                "Define manifold substantivalism as identifying physical spacetime "
                                "with the bare differentiable manifold M whose points possess "
                                "primitive trans-world identity independently of the metric field."
                            ),
                            "example_text": (
                                "Manifold substantivalism identifies physical spacetime with the "
                                "bare differentiable manifold M underlying models <M, g, T> of "
                                "general relativity (cf. Earman and Norton 1987, p. 518). On this "
                                "view, individual spacetime points retain their numerical identity "
                                "independently of which metric and stress-energy tensors occupy them."
                            ),
                            "draft_text": (
                                "Manifold substantivalism identifies physical spacetime with the "
                                "bare differentiable manifold M underlying models of general "
                                "relativity (cf. Earman and Norton 1987, p. 518). Individual "
                                "spacetime points are thereby treated as autonomous particulars "
                                "whose identities do not depend on the metric tensor g."
                            ),
                        },
                        {
                            "job": (
                                "Specify a hole diffeomorphism d: M -> M that acts as the identity "
                                "everywhere outside an open spacetime region H while smoothly "
                                "permuting points inside H."
                            ),
                            "example_text": (
                                "Now select an open precompact region H of M—the 'hole'—and a "
                                "smooth diffeomorphism d: M -> M that reduces to the identity map "
                                "everywhere outside H while shifting points non-trivially within H. "
                                "Pushing forward the dynamical fields yields a dragged model "
                                "<M, d*g, d*T> that agrees completely with <M, g, T> outside H."
                            ),
                            "draft_text": (
                                "Let H be a precompact open subset of M and let d: M -> M be a "
                                "smooth hole diffeomorphism equal to the identity outside H but "
                                "non-trivial inside H. Pushing forward the metric and matter fields "
                                "produces a second model <M, d*g, d*T> identical to <M, g, T> "
                                "everywhere outside H."
                            ),
                        },
                        {
                            "job": (
                                "Show why general covariance guarantees that both the original "
                                "model and the hole-dragged model satisfy Einstein's field equations."
                            ),
                            "example_text": (
                                "Because Einstein's field equations are generally covariant under "
                                "active diffeomorphisms, <M, d*g, d*T> is an exact dynamically "
                                "permissible solution whenever <M, g, T> is. Any theory whose laws "
                                "treat diffeomorphic models as distinct physical histories faces an "
                                "immediate question about which history actually unfolds inside H."
                            ),
                            "draft_text": "",
                        },
                    ],
                },
                {
                    "job": (
                        "Derive radical indeterminism via Leibniz Equivalence and explain why "
                        "determinism cannot be treated purely as a priori metaphysics—yet fails "
                        "here for purely ontological reasons."
                    ),
                    "parts": [
                        {
                            "job": (
                                "State Leibniz Equivalence and demonstrate how manifold "
                                "substantivalism violates it by assigning distinct metric values "
                                "to the very same spacetime point p inside H."
                            ),
                            "example_text": (
                                "Leibniz Equivalence holds that diffeomorphic models represent "
                                "the very same physical situation. Manifold substantivalism must "
                                "reject Leibniz Equivalence, however, because inside H the two "
                                "models disagree over whether a given point p bears curvature "
                                "value g(p) or d*g(p)."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Show that denying Leibniz Equivalence forces physical laws to "
                                "leave the state inside H underdetermined even when the entire "
                                "past and exterior of H are fixed."
                            ),
                            "example_text": (
                                "Once <M, g, T> and <M, d*g, d*T> are counted as genuinely distinct "
                                "physical worlds, fixing the complete physical state on every "
                                "spacelike hypersurface prior to H fails to determine what happens "
                                "within H. Radical breakdown of determinism follows for arbitrarily "
                                "small regions of spacetime."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Clarify Earman and Norton's methodological moral: determinism "
                                "should stand or fall on empirical physics, never fail trivially "
                                "merely because of surplus substantivalist metaphysics."
                            ),
                            "example_text": (
                                "As Earman and Norton (1987, p. 524) emphasize, determinism may "
                                "well fail in nature for genuine physical reasons, such as quantum "
                                "stochasticity or naked singularities. What is unacceptable is "
                                "allowing determinism to fail a priori solely to preserve invisible "
                                "haecceitistic differences among bare manifold points."
                            ),
                            "draft_text": "",
                        },
                    ],
                },
            ],
        },
        {
            "title": "2. Maudlin's Metric Essentialist Reply",
            "job": (
                "Articulate Tim Maudlin's metric essentialist defense of substantivalism and "
                "explain how making metric relations metaphysically essential to spacetime "
                "points blocks hole diffeomorphisms from representing distinct physical possibilities."
            ),
            "paragraphs": [
                {
                    "job": (
                        "Present Maudlin's distinction between manifold substantivalism and "
                        "metric essentialism."
                    ),
                    "parts": [
                        {
                            "job": (
                                "Introduce Maudlin's thesis that spacetime points bear their "
                                "spatiotemporal metric relations essentially rather than accidentally."
                            ),
                            "example_text": (
                                "Tim Maudlin (1988; 1990) replies that the hole argument targets "
                                "only an unforced haecceitistic version of substantivalism. On "
                                "Maudlin's metric essentialism, a spacetime point cannot exist at "
                                "all without standing in the very metric relations g assigns to it."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Explain why the hole-dragged model <M, d*g, d*T> fails to depict "
                                "a metaphysically possible redistribution of metric properties "
                                "over the same points."
                            ),
                            "example_text": (
                                "If point p inside H has its metrical profile essentially, then "
                                "there is no genuine metaphysical possibility in which that very "
                                "point p instead instantiates the shifted metric value d*g(p). "
                                "At most, <M, d*g, d*T> is a mathematical relabeling of the "
                                "original substantival spacetime rather than a competing physical world."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Summarize how metric essentialism restores determinism while "
                                "retaining an ontological commitment to concrete spacetime points."
                            ),
                            "example_text": (
                                "Because only one metaphysical possibility corresponds to each "
                                "equivalence class of isometric models, Einstein's equations once "
                                "again uniquely fix the physical future inside H. Metric "
                                "essentialism thus claims to keep real spacetime points without "
                                "paying the price of hole indeterminism."
                            ),
                            "draft_text": "",
                        },
                    ],
                },
                {
                    "job": (
                        "Contrast metric essentialism in dynamic general relativity with benign "
                        "essentialism in fixed classical backgrounds."
                    ),
                    "parts": [
                        {
                            "job": (
                                "Note why essential geometry looks harmless in Newtonian or "
                                "Minkowski spacetime where the metric background is non-dynamical."
                            ),
                            "example_text": (
                                "In Newtonian or special-relativistic physics, where spacetime "
                                "geometry is fixed across all nomologically possible histories, "
                                "holding geometric relations essential to points appears modally "
                                "innocuous. The same manifold of points can still host arbitrarily "
                                "different counterfactual trajectories of matter."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Explain how general relativity couples the metric tensor g "
                                "directly to the stress-energy tensor T via Einstein's equations."
                            ),
                            "example_text": (
                                "In general relativity, by contrast, the metric g is a dynamical "
                                "field coupled directly to matter-energy T through G_ab = 8*pi*T_ab. "
                                "Any slight counterfactual perturbation in the distribution of "
                                "matter alters the metric curvature across the entire future light cone."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Set up the modal dilemma that dynamic metric-matter coupling "
                                "creates for the metric essentialist."
                            ),
                            "example_text": (
                                "This dynamical coupling forces metric essentialism into a sharp "
                                "modal consequence regarding ordinary counterfactual claims. "
                                "Whenever matter could have moved differently, the resulting "
                                "spacetime cannot contain any of the actual world's points."
                            ),
                            "draft_text": "",
                        },
                    ],
                },
            ],
        },
        {
            "title": "3. The Modal Cost: From Substantival Points to Structural Roles",
            "job": (
                "Argue that metric essentialism strips spacetime points of counterfactual "
                "independence from matter-energy distributions, collapsing substantivalism "
                "into sophisticated structuralism."
            ),
            "paragraphs": [
                {
                    "job": (
                        "Press the counterfactual fragility objection (Norton, Butterfield) and "
                        "evaluate counterpart-theoretic repairs."
                    ),
                    "parts": [
                        {
                            "job": (
                                "Present the counterfactual fragility objection: if I had raised "
                                "my hand a moment earlier, the perturbed gravitational field would "
                                "annihilate every spacetime point in the future light cone."
                            ),
                            "example_text": (
                                "Consider the modest counterfactual that an experimenter shifted "
                                "a lead sphere one centimeter to the left at t = 0. Because the "
                                "perturbed gravitational wave alters g everywhere in the causal "
                                "future, metric essentialism entails that none of our actual "
                                "future spacetime points would even have existed."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Examine Maudlin's counterpart-theoretic reply that cross-world "
                                "spatiotemporal 'here'-talk relies on approximate similarity "
                                "relations rather than strict trans-world identity."
                            ),
                            "example_text": (
                                "Maudlin responds by invoking David Lewis's counterpart theory: "
                                "ordinary counterfactuals about what would have happened 'here' "
                                "require only a closely similar counterpart point in another "
                                "spacetime, not literal trans-world identity. Approximate metric "
                                "matching suffices to underwrite everyday modal discourse."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Argue that appealing to counterpart similarity abandons the "
                                "historical hallmark of substantivalism—spacetime as a container "
                                "capable of hosting different material histories."
                            ),
                            "example_text": (
                                "Yet traditional substantivalism earned its explanatory force "
                                "precisely by treating spacetime as an arena that persists across "
                                "alternative arrangements of matter (cf. Newton's bucket argument). "
                                "A container that vanishes under every slight rearrangement of "
                                "its contents is no longer an independent ontological substrate."
                            ),
                            "draft_text": "",
                        },
                    ],
                },
                {
                    "job": (
                        "Conclude that metric essentialism converges with spacetime structural "
                        "realism, resolving the substantivalism/relationism debate structurally."
                    ),
                    "parts": [
                        {
                            "job": (
                                "Show that individuating points wholly through their place in the "
                                "metric-causal web leaves zero ontological residue separating "
                                "points from structural nexus-roles."
                            ),
                            "example_text": (
                                "Once spacetime points have neither intrinsic non-structural "
                                "natures nor modal independence from the metric-causal network, "
                                "their identity conditions are exhausted by their structural place "
                                "in an isometry class of Lorentzian geometries. Points become "
                                "pure nexus-roles individuated by relations."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Connect this convergence to ontic structural realism about "
                                "general-relativistic spacetime."
                            ),
                            "example_text": (
                                "This position converges directly with spacetime structural "
                                "realism, which takes the diffeomorphism-invariant metric "
                                "structure—rather than bare haecceitistic individuals or "
                                "matter-bound relations alone—as physically fundamental."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Restate the paper's synthesis: the hole argument eliminates "
                                "primitive point-haecceities and reveals structuralism as the "
                                "stable core of post-hole spacetime ontology."
                            ),
                            "example_text": (
                                "The enduring achievement of the hole argument, therefore, is not "
                                "a revival of classical relationism, nor is it answered by "
                                "relabeling points with essential metrics. Rather, it forces any "
                                "viable realism about general-relativistic spacetime to become "
                                "thoroughly structural."
                            ),
                            "draft_text": "",
                        },
                    ],
                },
            ],
        },
    ],
}


def seed_sample_paper(db: "Database") -> dict[str, Any]:
    """Insert and return a fresh copy of the built-in philosophy outline."""
    return db.create_paper_from_tree(copy.deepcopy(SAMPLE_PAPER_TREE))


def ensure_seeded(db: "Database") -> dict[str, Any] | None:
    """Seed the sample philosophy outline if the database currently has zero papers."""
    if db.count_papers() == 0:
        return seed_sample_paper(db)
    return None
