"""Built-in scholarly philosophy demo outline seeded on first boot or on user request."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

from .db import ValidationError

if TYPE_CHECKING:
    from .db import Database

DEFAULT_TEMPLATE_ID = "hole_argument"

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


NEWTONS_BUCKET_PAPER_TREE: dict[str, Any] = {
    "title": "Newton's Rotating Bucket, Inertial Structure, and Neo-Newtonian Spacetime",
    "author": "A. Scholar",
    "thesis": (
        "Although Newton's rotating bucket experiment refutes strict Cartesian relationism "
        "by revealing dynamically efficacious inertial effects absent relative surface motion, "
        "the experiment establishes only an invariant affine inertial structure—Neo-Newtonian "
        "spacetime—rather than Newton's surplus ontology of absolute rest and velocity."
    ),
    "sections": [
        {
            "title": "1. The Scholium Bucket Experiment Against Cartesian Relationism",
            "job": (
                "Reconstruct Newton's rotating water-bucket thought experiment in the Principia "
                "Scholium so that its exact dialectical target—Descartes's local-contiguity "
                "relationism—and its empirical premise are sharply separated."
            ),
            "paragraphs": [
                {
                    "job": (
                        "Contrast Descartes's relational definition of true motion with the "
                        "four dynamical stages of Newton's suspended water bucket."
                    ),
                    "parts": [
                        {
                            "job": (
                                "State Descartes's relationalist definition of motion as transfer "
                                "relative to immediately contiguous surrounding bodies."
                            ),
                            "example_text": (
                                "In the Principles of Philosophy, Descartes defines true motion "
                                "strictly as the translation of a body from the vicinity of those "
                                "bodies immediately contiguous to it (Part II, art. 25). On this "
                                "local relational account, any body at rest with respect to its "
                                "enclosing vessel possesses zero genuine motion."
                            ),
                            "draft_text": (
                                "Descartes characterizes true motion purely relationally as the "
                                "translation of a body away from the immediately contiguous matter "
                                "that surrounds it. Consequently, water stationary relative to its "
                                "enclosing bucket walls counts as strictly at rest on the "
                                "Cartesian definition."
                            ),
                        },
                        {
                            "job": (
                                "Contrast the initial stage (bucket spinning, water flat) with the "
                                "co-rotating stage (zero relative motion, water surface concave)."
                            ),
                            "example_text": (
                                "When Newton releases the tightly twisted cord, the bucket spins "
                                "rapidly while the water initially lags behind and stays flat, "
                                "exhibiting maximal relative motion yet zero centrifugal ascent. "
                                "Once friction drags the water into steady co-rotation, relative "
                                "motion between water and bucket vanishes, yet the water climbs "
                                "the walls into a pronounced concave paraboloid."
                            ),
                            "draft_text": (
                                "Immediately after the twisted cord is released, the bucket spins "
                                "swiftly past the flat water, combining maximal relative motion "
                                "with no centrifugal curvature. Once friction brings the water "
                                "into steady co-rotation, relative motion disappears entirely even "
                                "as the water climbs the sides into a concave surface."
                            ),
                        },
                        {
                            "job": (
                                "Draw Newton's direct anti-Cartesian inference: centrifugal "
                                "endeavor to recede from the axis tracks non-relative rotation, "
                                "not motion relative to contiguous boundaries."
                            ),
                            "example_text": (
                                "Because the concave deformation peaks precisely when relative "
                                "motion with the bucket drops to zero, Newton concludes that "
                                "centrifugal effects cannot be explained by Cartesian contiguity "
                                "relations. True circular motion must instead involve acceleration "
                                "with respect to an underlying spatial standard."
                            ),
                            "draft_text": "",
                        },
                    ],
                },
                {
                    "job": (
                        "Extend the challenge via Newton's rotating globes in empty space and "
                        "isolate the explanatory burden placed on any relationalist reply."
                    ),
                    "parts": [
                        {
                            "job": (
                                "Introduce the two-globes-connected-by-a-cord thought experiment "
                                "in an otherwise empty universe."
                            ),
                            "example_text": (
                                "Newton sharpens the point by imagining two globes joined by a "
                                "taut cord in an otherwise empty cosmos where no external reference "
                                "bodies exist at all. Tension in the cord—and its variation under "
                                "applied transverse impulses—still reveals both the magnitude and "
                                "sense of rotation."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Explain why both experiments expose an explanatory asymmetry "
                                "between inertial states and non-inertial accelerations."
                            ),
                            "example_text": (
                                "Taken together, the bucket and two-globes cases show that "
                                "classical dynamics distinguishes sharply between unaccelerated "
                                "inertial trajectories and accelerated rotations. Any adequate "
                                "ontology of mechanics must furnish a physical ground for this "
                                "dynamical distinction."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Flag the crucial inferential gap between refuting local "
                                "relationism and establishing Newton's full absolute space."
                            ),
                            "example_text": (
                                "Crucially, however, showing that local relative velocities fail "
                                "to ground inertial effects does not automatically justify "
                                "Newton's stronger claim that absolute space persists across time "
                                "with well-defined absolute rest. That further inference requires "
                                "separate scrutiny."
                            ),
                            "draft_text": "",
                        },
                    ],
                },
            ],
        },
        {
            "title": "2. Machian and Dynamic Relationist Rejoinders",
            "job": (
                "Evaluate Ernst Mach's distant-masses reply and modern relationalist attempts "
                "to recover inertial structure without positing substantival spacetime."
            ),
            "paragraphs": [
                {
                    "job": (
                        "Present Mach's critique of Newton's bucket and his proposal to ground "
                        "inertia in the global distribution of cosmic matter."
                    ),
                    "parts": [
                        {
                            "job": (
                                "Articulate Mach's empirical objection that Newton never tested "
                                "the bucket in an empty universe devoid of the fixed stars."
                            ),
                            "example_text": (
                                "Ernst Mach (1883) protests that Newton's experiment actually "
                                "contrasts water rotating relative to the distant stellar masses "
                                "with water at rest relative to them. No terrestrial laboratory "
                                "can verify whether thick bucket walls or an empty cosmos would "
                                "preserve the same concave surface."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Formulate Mach's principle: local inertial frames are determined "
                                "relationally by the global mass-energy distribution of the universe."
                            ),
                            "example_text": (
                                "Mach therefore proposes rewriting mechanics directly in terms of "
                                "inter-particle distances so that centrifugal forces arise solely "
                                "from rotation relative to the average distribution of cosmic "
                                "matter. On this picture, inertial resistance is a global "
                                "relational interaction rather than friction against absolute space."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Note the conceptual appeal of Machian relationism: it eliminates "
                                "unobservable absolute velocities and honors Leibniz's principle "
                                "of sufficient reason."
                            ),
                            "example_text": (
                                "If viable, Machian mechanics would fulfill Leibniz's campaign "
                                "against idle absolute structure by eliminating kinematic shifts "
                                "that leave every inter-body distance unchanged. Only observable "
                                "material configurations would enter the fundamental laws."
                            ),
                            "draft_text": "",
                        },
                    ],
                },
                {
                    "job": (
                        "Press the dynamical and relativistic objections (Sklar, Earman) showing "
                        "why pure relationism struggles to recover classical and relativistic inertia."
                    ),
                    "parts": [
                        {
                            "job": (
                                "Raise the problem of initial-value underdetermination for "
                                "strictly distance-based relational dynamics (Barbour-Bertotti "
                                "zero-angular-momentum constraint)."
                            ),
                            "example_text": (
                                "Relational reformulations of Newtonian mechanics can match "
                                "standard trajectories only by restricting the cosmos to zero "
                                "total angular momentum, excluding rotating-universe initial "
                                "conditions by fiat (cf. Earman 1989, ch. 5). Ordinary initial "
                                "positions and relative velocities fail to fix subsequent motion."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Evaluate Sklar's maneuver of treating absolute acceleration as "
                                "a primitive monadic property of bodies rather than a relation "
                                "to space."
                            ),
                            "example_text": (
                                "Lawrence Sklar (1974) explores attributing 'absolute "
                                "acceleration' as a primitive non-relational property of matter "
                                "itself. Yet positing unanalyzed accelerational dispositions "
                                "merely relocates the geometric structure of inertial trajectories "
                                "into a bloated catalogue of brute dynamical laws."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Note that general relativity itself admits empty and globally "
                                "rotating solutions (e.g., Godel spacetime) that defy strict "
                                "Machian reduction."
                            ),
                            "example_text": (
                                "Even in Einstein's general relativity, exact solutions such as "
                                "empty Minkowski spacetime and Godel's rotating cosmos exhibit "
                                "well-defined local compasses of inertia unfixed by cosmic "
                                "matter. Pure Machian relationism thus remains under-supported "
                                "by our best physical theories."
                            ),
                            "draft_text": "",
                        },
                    ],
                },
            ],
        },
        {
            "title": "3. Neo-Newtonian Spacetime: Eliminating Surplus Absolute Rest",
            "job": (
                "Show that Galileo-invariant Neo-Newtonian spacetime supplies the exact "
                "minimal affine geometry required by Newton's bucket while excising Newton's "
                "epistemically idle absolute velocity."
            ),
            "paragraphs": [
                {
                    "job": (
                        "Apply the Leibniz kinematic-boost argument to diagnose why Newton's "
                        "absolute space contains dynamically redundant structure."
                    ),
                    "parts": [
                        {
                            "job": (
                                "Recapitulate Leibniz's kinematic-shift objection: boosting every "
                                "body in the universe by a constant velocity v preserves all "
                                "forces and Newtonian predictions."
                            ),
                            "example_text": (
                                "As Leibniz urged against Clarke, uniformly boosting the entire "
                                "material universe by a constant velocity leaves every force, "
                                "relative acceleration, and empirical prediction of Newtonian "
                                "mechanics strictly invariant. Absolute rest makes no observable "
                                "dynamical difference."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Formulate the symmetry-matching principle (Earman): a spacetime "
                                "ontology should posit no more geometric structure than the "
                                "dynamical symmetries require."
                            ),
                            "example_text": (
                                "Following Earman's (1989, p. 46) adequacy condition, the "
                                "spacetime symmetries of a well-formulated physical theory ought "
                                "to match its dynamical symmetries. Newtonian absolute space "
                                "violates this principle by encoding cross-time spatial point "
                                "identity that Galilean-invariant dynamics ignores."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Identify the exact mathematical feature responsible for the "
                                "bucket's concavity: absolute acceleration, not absolute velocity."
                            ),
                            "example_text": (
                                "What the bucket experiment genuinely requires is an objective "
                                "distinction between straight (inertial) and curved (accelerated) "
                                "worldlines across spacetime. It never requires identifying a "
                                "spatial point at time t1 with the 'same' point at time t2."
                            ),
                            "draft_text": "",
                        },
                    ],
                },
                {
                    "job": (
                        "Construct Neo-Newtonian (Galilean) spacetime and conclude what the "
                        "bucket truly establishes for spacetime metaphysics."
                    ),
                    "parts": [
                        {
                            "job": (
                                "Define Neo-Newtonian spacetime via absolute simultaneity slices, "
                                "Euclidean spatial metrics, and a flat affine connection."
                            ),
                            "example_text": (
                                "Neo-Newtonian spacetime replaces Newtonian absolute space with "
                                "a four-dimensional manifold equipped with absolute temporal "
                                "planes, Euclidean metrics on each slice, and a flat affine "
                                "connection defining straight inertial worldlines. Galilean "
                                "boosts become exact automorphisms of this geometry."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Demonstrate how the affine connection directly explains the "
                                "concave water surface without reintroducing absolute rest."
                            ),
                            "example_text": (
                                "In Neo-Newtonian spacetime, particles of co-rotating water "
                                "follow helical worldlines that deviate objectively from the "
                                "geodesics of the affine connection, generating the inward "
                                "centripetal force and concave meniscus. Yet no inertial frame "
                                "is singled out as absolutely at rest."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Synthesize the paper's thesis: Newton's bucket vindicates "
                                "realist affine spacetime structure rather than classical "
                                "absolute space or pure relationism."
                            ),
                            "example_text": (
                                "The lasting philosophical lesson of Newton's bucket is therefore "
                                "neither naive absolute space nor austere Cartesian relationism. "
                                "Instead, the experiment shows that physics commits us to the "
                                "minimal real geometric structure—an inertial affine connection—"
                                "that our dynamical symmetries demand."
                            ),
                            "draft_text": "",
                        },
                    ],
                },
            ],
        },
    ],
}

RELATIVITY_ETERNALISM_PAPER_TREE: dict[str, Any] = {
    "title": "Special Relativity, Frame-Relative Simultaneity, and the Case for Eternalism",
    "author": "A. Scholar",
    "thesis": (
        "Because special relativity replaces absolute cosmic simultaneity with invariant "
        "Minkowski light-cone structure, the Rietdijk-Putnam argument forces temporal "
        "presentists into an unmotivated dilemma between solipsistic point-presentism "
        "and an empirically undetectable privileged foliation—leaving eternalism the most "
        "coherent ontology of relativistic time."
    ),
    "sections": [
        {
            "title": "1. Minkowski Spacetime and the Relativity of Simultaneity",
            "job": (
                "Set out the geometric content of special relativity so that frame-relative "
                "simultaneity and invariant light-cone structure are clearly distinguished "
                "from mere observational delay."
            ),
            "paragraphs": [
                {
                    "job": (
                        "Present Einstein's light-signal synchrony and explain how Lorentz "
                        "boosts tilt hyperplanes of simultaneity across spacelike regions."
                    ),
                    "parts": [
                        {
                            "job": (
                                "Define standard Einstein synchrony and the invariance of the "
                                "Minkowski spacetime interval ds^2 across inertial frames."
                            ),
                            "example_text": (
                                "In special relativity, inertial observers synchronize distant "
                                "clocks via symmetric light-signal round trips, yielding inertial "
                                "coordinates that preserve the invariant Minkowski interval "
                                "ds^2 = -c^2 dt^2 + dx^2 + dy^2 + dz^2 (Einstein 1905, sec. 1). "
                                "What remains frame-independent is not temporal separation dt "
                                "alone, but this four-dimensional spatio-temporal metric."
                            ),
                            "draft_text": (
                                "Special relativity replaces separate Newtonian intervals of space "
                                "and time with the invariant four-dimensional Minkowski metric "
                                "preserved across all inertial coordinate systems. Distant clocks "
                                "are synchronized within each inertial frame by Einstein's "
                                "symmetric light-signal convention."
                            ),
                        },
                        {
                            "job": (
                                "Show that events at spacelike separation lack an invariant "
                                "temporal ordering across relatively moving inertial observers."
                            ),
                            "example_text": (
                                "Whenever two events e1 and e2 lie at spacelike separation—"
                                "outside one another's light cones—Lorentz transformations tilt "
                                "planes of constant coordinate time so that e1 precedes e2 in one "
                                "frame, is simultaneous with e2 in a second, and follows e2 in a "
                                "third. No physical signal can single out one ordering over another."
                            ),
                            "draft_text": (
                                "For any pair of spacelike-separated events lying outside each "
                                "other's light cones, Lorentz boosts tilt hyperplanes of constant "
                                "time so that their temporal order reverses between inertial "
                                "frames. Consequently, distant simultaneity is frame-relative "
                                "rather than an invariant relation of Minkowski geometry."
                            ),
                        },
                        {
                            "job": (
                                "Clarify why the relativity of simultaneity is a geometric fact "
                                "about Minkowski spacetime rather than an epistemic illusion of "
                                "finite light travel time."
                            ),
                            "example_text": (
                                "Crucially, this relativity of simultaneity persists even after "
                                "every observer fully subtracts light-travel delays from raw "
                                "visual signals. Minkowski spacetime simply contains no "
                                "Lorentz-invariant foliation into unique global spatial slices."
                            ),
                            "draft_text": "",
                        },
                    ],
                },
                {
                    "job": (
                        "Contrast presentism and eternalism in metaphysical terms and state "
                        "what presentism requires of global simultaneity."
                    ),
                    "parts": [
                        {
                            "job": (
                                "Define ontic presentism (only present entities exist simpliciter) "
                                "and eternalism (past, present, and future events are equally real)."
                            ),
                            "example_text": (
                                "Ontic presentism maintains that only currently present objects "
                                "and events exist simpliciter, whereas eternalism (the block "
                                "universe view) holds that past, present, and future spacetime "
                                "regions share equal ontological standing. On eternalism, 'now' "
                                "functions indexically like 'here'."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Explain why non-solipsistic presentism requires a frame-invariant, "
                                "transitive relation of cosmic co-presence across space."
                            ),
                            "example_text": (
                                "To avoid collapsing reality into a single point-event, presentism "
                                "needs an objective, spatially extended hyperplane separating "
                                "what exists right now from what is merely past or not yet real. "
                                "Existence simpliciter cannot plausibly vary with an observer's "
                                "state of motion."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Preview the collision between presentism's need for absolute "
                                "co-presence and special relativity's Lorentz invariance."
                            ),
                            "example_text": (
                                "Because Minkowski geometry supplies no Lorentz-invariant global "
                                "present, special relativity places immediate pressure on "
                                "presentist metaphysics. The Rietdijk-Putnam argument turns this "
                                "geometric mismatch into an explicit deduction of eternalism."
                            ),
                            "draft_text": "",
                        },
                    ],
                },
            ],
        },
        {
            "title": "2. The Rietdijk-Putnam Argument and Stein's Causal Reply",
            "job": (
                "Reconstruct the Rietdijk-Putnam-Penrose deduction of eternalism from frame-"
                "relative simultaneity and assess Howard Stein's relativistic critique of "
                "Putnam's transitivity premises."
            ),
            "paragraphs": [
                {
                    "job": (
                        "Reconstruct Putnam's (1967) argument using two passing observers and "
                        "the transitivity of ontological reality."
                    ),
                    "parts": [
                        {
                            "job": (
                                "Set up the two-observer crossing scenario (Putnam 1967; "
                                "Penrose's Andromeda fleet) where observer B moves past observer A."
                            ),
                            "example_text": (
                                "Suppose observers A and B coincide at spacetime event o while B "
                                "walks briskly toward a distant galaxy (cf. Putnam 1967, p. 242; "
                                "Penrose 1989). Because B's simultaneity hyperplane tilts upward "
                                "along the direction of motion, an event e in A's absolute future "
                                "lies directly on B's present slice."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "State Putnam's premises: no privileged observer, co-reality of "
                                "simultaneous events, and transitivity of the 'is real for' relation."
                            ),
                            "example_text": (
                                "Putnam invokes three principles: all inertial observers are "
                                "metaphysically on par, every event simultaneous with an observer "
                                "in their rest frame is real for them, and the relation 'is real "
                                "for' is transitive. Since B is real for A at o and e is real "
                                "for B, future event e must already be real for A."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Derive the block-universe conclusion: every event in the future "
                                "of A is equally real with the present."
                            ),
                            "example_text": (
                                "Iterating this tilted-plane construction for arbitrary velocities "
                                "and distances sweeps out the entire future light cone of o. "
                                "Nothing ontological separates future events from present ones, "
                                "establishing eternalism directly from Lorentz covariance."
                            ),
                            "draft_text": "",
                        },
                    ],
                },
                {
                    "job": (
                        "Examine Howard Stein's (1968; 1991) theorem showing that relativistic "
                        "becoming can be defined invariantly only along the past light cone."
                    ),
                    "parts": [
                        {
                            "job": (
                                "Explain Stein's objection that Putnam illegitimately presupposes "
                                "a pre-relativistic 'present-for-an-observer' slice."
                            ),
                            "example_text": (
                                "Howard Stein (1968, p. 14) replies that Putnam smuggles "
                                "Newtonian thinking into special relativity by letting an "
                                "observer's coordinate hyperplane define ontological co-presence. "
                                "In Minkowski spacetime, coordinate simultaneity is a mere "
                                "conventional foliation with no intrinsic physical authority."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "State Stein's theorem: the only nontrivial Lorentz-invariant, "
                                "transitive, reflexive 'already definite as of x' relation is "
                                "the causal past light cone."
                            ),
                            "example_text": (
                                "Stein (1991) proves that if a relativistic relation R(x, y) "
                                "('y is already definite as of x') is Lorentz-invariant, "
                                "reflexive, transitive, and non-universal, then R(x, y) must hold "
                                "precisely when y lies in the causal past of x. Every spacelike-"
                                "separated event remains mutually indeterminate."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Show why Stein's point-localized becoming fails to rescue "
                                "traditional global presentism."
                            ),
                            "example_text": (
                                "While Stein's theorem blocks a hasty deduction of eternalism "
                                "from coordinate slices alone, it offers cold comfort to "
                                "presentists. Restricting 'what exists now' to a single spacetime "
                                "point or its past light cone abandons spatially extended "
                                "co-presence altogether."
                            ),
                            "draft_text": "",
                        },
                    ],
                },
            ],
        },
        {
            "title": "3. The Presentist Dilemma: Solipsism or Hidden Foliations",
            "job": (
                "Evaluate contemporary presentist defenses—privileged-foliation neo-Lorentzianism "
                "and cosmological-time proposals—and argue that eternalism remains superior on "
                "explanatory and methodological grounds."
            ),
            "paragraphs": [
                {
                    "job": (
                        "Assess neo-Lorentzian privileged-foliation presentism (Markosian, "
                        "Prior, Craig) against scientific parsimony."
                    ),
                    "parts": [
                        {
                            "job": (
                                "Present the neo-Lorentzian reply: special relativity captures "
                                "only observable symmetries while an underlying privileged "
                                "hyperplane defines absolute metaphysical presentness."
                            ),
                            "example_text": (
                                "Several presentists (e.g., Prior 1970; Markosian 2004) concede "
                                "Lorentz invariance for all empirical measurements while positing "
                                "a metaphysically privileged foliation that picks out the true "
                                "cosmic present. On this neo-Lorentzian view, Einsteinian "
                                "physics simply fails to detect absolute simultaneity."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Critique privileged foliations as empirically idle structure "
                                "violating symmetry-based ontological parsimony."
                            ),
                            "example_text": (
                                "Positing an in-principle undetectable global present, however, "
                                "repeats the exact methodological vice that eliminated Newton's "
                                "absolute rest and the luminiferous aether. A metaphysical "
                                "foliation decoupled from every dynamical law adds surplus "
                                "structure without explanatory payoff."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Examine whether cosmic time in FLRW cosmology rescues an "
                                "objective global present in general relativity."
                            ),
                            "example_text": (
                                "Appeals to the cosmic-time slicing of idealized FLRW models fare "
                                "little better, since that foliation is an accidental, approximate "
                                "feature of large-scale matter smoothness rather than a fundamental "
                                "law of general relativity. Local inhomogeneities and non-FRW "
                                "solutions possess no privileged universal clock."
                            ),
                            "draft_text": "",
                        },
                    ],
                },
                {
                    "job": (
                        "Defend eternalism against the 'frozen block' worry and conclude "
                        "with a unified relativistic metaphysics of time."
                    ),
                    "parts": [
                        {
                            "job": (
                                "Address the objection that eternalism eliminates real change "
                                "and temporal passage."
                            ),
                            "example_text": (
                                "Critics often object that eternalism reduces temporal becoming "
                                "to a static four-dimensional geometry devoid of genuine change. "
                                "Yet change consists in qualitative variation along timelike "
                                "worldlines governed by asymmetric thermodynamic and causal "
                                "structure—none of which requires a moving ontological spotlight."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Show how eternalism aligns seamlessly with the invariant "
                                "geometric primitives of both special and general relativity."
                            ),
                            "example_text": (
                                "By treating four-dimensional spacetime events as equally real, "
                                "eternalism takes the Lorentzian metric and light-cone structure "
                                "at face value without fabricating unobservable cosmic slices. "
                                "Local proper time along worldlines replaces absolute cosmic time."
                            ),
                            "draft_text": "",
                        },
                        {
                            "job": (
                                "Restate the paper's synthesis: presentism survives relativity "
                                "only via solipsism or empirically idle foliations, confirming "
                                "eternalism as the disciplined ontology of relativistic time."
                            ),
                            "example_text": (
                                "Special relativity thus leaves presentism caught between "
                                "point-solipsism and an undetectable privileged hyperplane. "
                                "Eternalism dissolves that dilemma cleanly by aligning our "
                                "metaphysics of time with the invariant causal geometry of "
                                "modern physics."
                            ),
                            "draft_text": "",
                        },
                    ],
                },
            ],
        },
    ],
}

PAPER_TEMPLATES: dict[str, dict[str, Any]] = {
    "hole_argument": {
        "id": "hole_argument",
        "name": "The Hole Argument & Metric Essentialism",
        "subtitle": "General Relativity -> Spacetime Ontology",
        "description": (
            "Einstein-Earman-Norton hole diffeomorphisms, Leibniz Equivalence, Maudlin's "
            "metric essentialism, and counterfactual fragility."
        ),
        "tree": SAMPLE_PAPER_TREE,
    },
    "newtons_bucket": {
        "id": "newtons_bucket",
        "name": "Newton's Bucket & Neo-Newtonian Spacetime",
        "subtitle": "Classical Mechanics -> Inertial Structure",
        "description": (
            "Principia Scholium bucket and two-globes experiments, Machian relationism, "
            "Leibniz boosts, and Galilean affine spacetime."
        ),
        "tree": NEWTONS_BUCKET_PAPER_TREE,
    },
    "relativity_eternalism": {
        "id": "relativity_eternalism",
        "name": "Special Relativity & Eternalism",
        "subtitle": "Minkowski Spacetime -> Philosophy of Time",
        "description": (
            "Frame-relative simultaneity, the Rietdijk-Putnam argument, Stein's causal "
            "becoming theorem, and the presentist foliation dilemma."
        ),
        "tree": RELATIVITY_ETERNALISM_PAPER_TREE,
    },
}


def list_templates() -> list[dict[str, Any]]:
    """Return metadata summaries for all built-in physics-to-metaphysics paper templates."""
    items: list[dict[str, Any]] = []
    for tpl_id, entry in PAPER_TEMPLATES.items():
        tree = entry["tree"]
        sections = tree.get("sections") or []
        para_count = sum(len(s.get("paragraphs") or []) for s in sections)
        part_count = sum(
            len(p.get("parts") or [])
            for s in sections
            for p in (s.get("paragraphs") or [])
        )
        items.append(
            {
                "id": tpl_id,
                "slug": tpl_id.replace("_", "-"),
                "name": entry["name"],
                "subtitle": entry["subtitle"],
                "description": entry["description"],
                "title": tree["title"],
                "thesis": tree["thesis"],
                "section_count": len(sections),
                "paragraph_count": para_count,
                "part_count": part_count,
                "is_default": tpl_id == DEFAULT_TEMPLATE_ID,
            }
        )
    return items


def normalize_template_id(template_id: str | None = None) -> str:
    """Normalize built-in template slugs across hyphen and underscore forms."""
    if template_id is not None and not isinstance(template_id, str):
        raise ValidationError("'template' must be a string.")
    raw = (template_id or "").strip().lower()
    if not raw:
        return DEFAULT_TEMPLATE_ID
    resolved = raw.replace("-", "_")
    if resolved not in PAPER_TEMPLATES:
        available = ", ".join(PAPER_TEMPLATES.keys())
        raise ValidationError(
            f"Unknown template '{template_id}'. Available templates: {available}."
        )
    return resolved


def get_template_tree(template_id: str | None = None) -> dict[str, Any]:
    """Return a deep copy of the requested built-in template tree, or raise ValidationError."""
    resolved = normalize_template_id(template_id)
    tree = copy.deepcopy(PAPER_TEMPLATES[resolved]["tree"])
    tree["template_id"] = resolved
    return tree


def seed_sample_paper(db: "Database", template_id: str | None = None) -> dict[str, Any]:
    """Insert and return a fresh copy of the requested built-in philosophy outline."""
    return db.create_paper_from_tree(get_template_tree(template_id))


def ensure_seeded(db: "Database") -> dict[str, Any] | None:
    """Atomically seed the default sample philosophy outline if the database has zero papers."""
    return db.seed_paper_if_empty(get_template_tree(DEFAULT_TEMPLATE_ID))
