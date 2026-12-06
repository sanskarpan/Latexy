# Latexy landing page — redesign research & direction

Status: implemented on `design/landing-overhaul`. See §8 for the shipped file map.

## 1. What the current page actually is

The current homepage is an editorial "Review Desk":

- beige paper palette, Tinos serif, amber accent;
- one interactive résumé proof with Write / Review / Tailor / Export tabs;
- workflow, review, versions and source sections;
- FAQ and a closing CTA;
- `force-static` with client islands for the desk and motion.

Strengths: real HTML document preview, clear workflow, good accessibility intent, no fake screenshots.

Weaknesses found in review:

1. The visual language is quiet and familiar: cream paper + serif + amber is a common "editorial AI" look.
2. The hero promise is abstract ("A better résumé is a stronger you") and does not name the machine or the outcome.
3. The product's strongest differentiators — LaTeX typesetting, ATS parsing, tailoring, application ledger — are explained below the fold rather than demonstrated in the first screen.
4. The hero proof is a form-like review desk; the document feels like a widget, not an artifact.
5. There is no singular, screenshot-worthy interaction.
6. The page reads as a writing tool; it undersells the precision/typesetting identity.
7. Motion is decorative rather than narrative.
8. The top of the page does not answer "why this instead of Rezi/Teal/Canva?" in one line.

## 2. Reference patterns worth taking

| Reference | Pattern | What to borrow |
|---|---|---|
| Linear | Product UI is the hero; terse headline; dark precision | Show the actual proof, not an illustration |
| Vercel | Terminal/deploy animation as proof | A compile log / source-to-PDF proof |
| Raycast | Floating command palette with OS-level realism | A single artifact with tactile depth |
| Resend | Typography carries the brand | Serif display + mono details, no gradient soup |
| Attio | Announcement bar as a second headline | A thin "proof sheet" status strip |
| Clerk | Lead with the objection | "Most résumés are written. Few are edited." |
| Amie | Third-party validation above the headline | Only if real proof exists; never invent logos |
| Ellipsus | Document-as-hero for a writing tool; drafts/versions | Document as artifact, version narrative |
| By-Kin / Mat Voyce | Kinetic type as identity | Restrained type motion, not constant animation |
| Stripe | Value proposition as a real sentence | Specific outcome copy, not category jargon |
| Jobscan / Rezi | Live ATS score / parse preview | General ↔ Tailored document toggle with score |
| Teal / Enhancv | Tailoring and ATS-friendly templates | Explain the caveat: guidance, not a guarantee |

## 3. The chosen direction: PROOF

**Concept:** a proof sheet for your experience. The page is built like a typesetter's proof: ink, paper, registration marks, folio numbers, compile logs. The hero is a live document that can switch between a general version and a tailored version, with the ATS score and reviewed lines changing in place.

Why it wins:

- It makes the document the product, which is Latexy's real difference.
- Dark ink + warm paper is a dramatic departure from the current cream page and from generic AI SaaS.
- The General ↔ Tailored toggle is a real product mechanic, not a decorative animation.
- LaTeX becomes visible as craft (source, compile log, typeset output) without requiring the visitor to know LaTeX.
- The metaphor scales: proof, review, versions, export, application ledger.
- It can be built with the existing stack: React, Tailwind, Motion, Radix, CSS. No Three.js required.

### Visual system

- Ink: `#0a0b09`; paper: `#f7f2e6`; muted ink: `#b9b9ab`; line: `rgba(255,255,255,.14)`.
- Accents: proof lime `#d8ff4f` (primary), registration red `#ff5c35` (review/missing), soft blue `#8fb8ff` (source syntax only).
- Display: Instrument Serif (or a licensed editorial serif); UI: Geist; code/log: Geist Mono.
- Texture: 1px rules, crop marks, folio numbers, registration crosses, paper grain via CSS (no raster).
- Motion: compile-in page reveal, line highlight, score count, sticky proof; all reduced-motion safe.

### Page narrative

1. **Hero / proof** — headline, live source → PDF artifact, General/Tailored toggle, ATS score, compile log.
2. **The workflow** — Write → Review → Tailor → Export as a four-part proof strip.
3. **One document, every role** — stacked versions / diffs, not a generic card grid.
4. **The machine reads first** — parse preview, keyword matches, explicit "guidance, not a guarantee".
5. **A second pair of eyes** — line review with accept/reject, real copy.
6. **From application to offer** — ledger/pipeline, integrated as a document trail.
7. **Typeset, not templated** — LaTeX source, engines, PDF/text layer, templates.
8. **Closing proof / FAQ** — one clear CTA, no fake social proof.

### Signature interaction

A `General` / `Tailored` switch in the hero:

- General: ATS 62, one weak line, no role tags.
- Tailored: ATS 87, the line rewrites to "Designed the checkout flow with research and engineering.", matched keywords highlight, role tag appears, score counts up.
- Keyboard accessible, `aria-live` for the score, reduced-motion instant.

## 4. Stack recommendation

Use what is already installed:

- React 19 / Next 15 App Router, static page with client islands.
- Tailwind + existing CSS tokens; keep light/dark and high-contrast tokens.
- Motion (Framer Motion 14) for the few state transitions; CSS for ambient motion.
- Radix primitives for tabs/toggles; no new component framework required.
- `next/font` or Fontsource for Instrument Serif + Geist/Geist Mono.
- No Three.js/Spline/Rive for v1; they add weight without proving the product.
- Borrow patterns, not dependencies, from Magic UI / React Bits / Aceternity; copy only small source snippets if needed.

## 5. Constraints and risks

- `frontend/src/app/page.tsx` is `force-static`; keep the page server-rendered and hydrate only the proof desk.
- Marketing AGENTS.md: real selectable HTML document, no screenshots/raster as the main demo; keep brand mark/tokens; support reduced motion, touch, keyboard, 320px, high DPI; inspect real desktop/mobile renders.
- Existing quality tests are tightly coupled to `.rd-hero`, `review-desk`, `.rd-paper`, etc. A complete overhaul requires rewriting those tests, not just the page.
- The admin dashboard work is separate; landing work should go on a dedicated branch/worktree.
- No invented testimonials, customer logos, callback rates, or ATS guarantees. The current "4.2×" style metric in the concept board is placeholder and must not ship without a source.

## 6. Open decision

Pick a direction:

- **PROOF** — dark ink/paper, live document, General ↔ Tailored toggle. Recommended.
- **PRESS** — warm newsprint broadsheet, huge masthead, paper stack. Most editorial, least product-demo.
- **SIGNAL** — dark control room, ATS gauge, application pipeline. Most conventional SaaS.

Next step after the pick: build the real page on a dedicated branch, rewrite the landing quality tests, and verify 320/390/768/1440 in both themes.

## 7. 2026 hero research synthesis (27 live pages)

The strongest 2026 heroes are not posters; they are **working artifacts**: a live product view, a playable toy, a generated output, or a film the product itself made.

| Archetype | Exemplars | Mechanic | What Latexy should take |
|---|---|---|---|
| Living demo | Linear, Attio, Cursor, Vercel | One real task scripted through the product UI | One named résumé, tailored and compiled in a single loop |
| Composer | Bolt, v0, Lovable, Framer | First screen is the input; output appears beside it | Role chips / "What are you applying for?" that seed the specimen |
| Toy | Raycast, Supabase, Granola, Rive | One manipulable artifact with immediate response | General ↔ Tailored, PDF ↔ LaTeX, Human ↔ ATS |
| Film | Mercury, Runway, Figma | Directed loop or scroll-scrubbed film | Avoid for v1; a CSS typesetting loop is faster and on-brand |
| Reframe | Linear, Notion, Warp, Retool | New category name for a new actor | Reframe the job, not the dictionary; avoid "for teams and agents" |
| Conviction line | Attio, Mercury, Granola, Dia | 2–6 word opinion + artifact proof | "Your experience, set in type." or "Paste the job. See the diff." |
| Proof wall | Stripe, Mercury, Warp, Granola | Counts, named quotes, real outputs | Real PDFs and named users, never invented logos |
| Type event | Figma, Linear, Warp, Anthropic | Kinetic type as the lead visual | A short typesetting intro, not the whole hero |

**Overused in 2026:** "The [category] for teams and agents", centered H1 + gradient blob + glass cards, "AI-powered [category]", prompt box with no visible output, dark grid + mono eyebrow + green glow + "ship faster", abstract 3D blobs, infinite logo marquees, "10x / magic" without a mechanism.

**Recommended fusion:** *The Toy + The Composer*, with *The Conviction Line* as the H1.

The hero is a named specimen ("Alex Morgan — applying to Stripe, Senior Product Designer") with:

1. Role chips that swap the sample and job description.
2. A **Tailor** action that rewrites 3–5 bullets in place, highlights changed phrases, and moves a sample ATS meter (64 → 87).
3. A **PDF / LaTeX** flip showing the same document as a compiled page or real source.
4. A **Human / ATS** view showing extracted text, reading order, and ligature/format warnings.

This is one hero with four states, not four sections. It proves tailoring, typesetting, and PDF text pre-flight in the first screen.

### Copy variants to test

- **A (conversion):** "Paste the job. See the diff." — sub: "Latexy rewrites each bullet against the role, shows every change, and compiles a page you can defend."
- **B (positioning):** "LaTeX-quality. Without the LaTeX." — sub: "Guided fields when you want speed. Source when you want control. A PDF that looks like you meant it."
- **C (brand):** "Your experience, set in type." — sub: "Write, review, tailor, and compile. A quieter studio for the document that decides the next conversation."
- **D (trust):** "A tailored résumé. Without invented experience." — sub: "Every change is shown, sourced from your own history, and compiled to a clean PDF."

### Interaction build notes

- 12-second tailor loop: CSS keyframes + a small React state machine; `IntersectionObserver` starts it; pause on hover/focus; reduced motion shows the end state.
- Editable specimen: `contenteditable` for name/role/one bullet, layout reset, "sample — edits aren't saved" label.
- Job chips: static JSON samples, crossfade; keep LCP text server-rendered.
- PDF/LaTeX flip: two layers, CSS 3D transform, real `.tex`, reduced-motion crossfade.
- Human/ATS view: precomputed text layer, line numbers, warning legend; no server round-trip.
- Density slider (lower page): CSS variables, page count, "fits one page" badge.
- Import drop zone: only with a real backend; otherwise a clearly labeled sample.

### Section order

1. Hero: named specimen + role chips + Tailor + PDF/LaTeX + Human/ATS.
2. Proof strip: supported engines, import formats, "no invented experience", real numbers only.
3. "See every change": scroll-scrubbed diff, ATS delta with disclaimer.
4. "What the ATS reads": Human / ATS view.
5. "The page is the product": template gallery, hover re-typeset, density/one-page.
6. "Source when you want it": LaTeX editor, compile log, engine picker, error explanations.
7. "From application to offer": tracker with counts and attached résumé versions.
8. Personas: new grad, career switcher, academic, designer — real samples.
9. Named outcomes / testimonials, no job guarantees.
10. Pricing / FAQ / final CTA.

### Sources

Linear, Vercel, Supabase, Resend, Clerk, Warp, Cursor, Retool, Webflow, OpenAI, Anthropic, Perplexity, Lovable, v0, Bolt, Framer, Spline, Rive, Runway, Notion, Figma, Raycast, Granola, Attio, Mercury, Stripe, Arc/Dia. Plus Awwwards 2026 typography winners, Envato 2026 trends, Ellipsus, and the font-pairing/component-library research.

## 8. Implementation in this branch

The PROOF direction is now the production landing page:

- `frontend/src/app/page.tsx` renders the proof-sheet hero, workflow, review, versions, source, ledger, and FAQ as server HTML.
- `frontend/src/components/marketing/ProofDesk.tsx` owns the hero states: General / Tailored, PDF / LaTeX / ATS, and three target roles. Every control is disabled before hydration and the document remains selectable HTML. The tailored sheet keeps the original line visible as a struck-through proof mark, with the revision highlighted. Entering the viewport choreographs the strike, highlight, score and stamp; **Replay proof** runs the full General → Tailored transition with a counting score. Sheet-stack tabs, crop marks and a target/keyword strip make the artifact feel physical rather than like a dashboard card.
- `ProofReview`, `ProofVersions`, and `ProofSource` carry the review, version-diff, and compile demonstrations. `ProofWorkflow` and `ProofLedger` are server components.
- `frontend/src/app/landing-proof.css` contains the ink/paper token scope, type scale, registration marks, responsive rules, high-contrast/forced-colors treatment, and reduced-motion floor.
- `frontend/src/components/marketing/proof-fonts.ts` self-hosts Instrument Serif and Geist Mono through `next/font`; Geist Sans remains the existing UI face.
- The old editorial implementation is left in place for reference but is no longer imported by the landing route. The obsolete landing specs were replaced by `e2e/quality/landing-proof.spec.ts`.
- `src/__tests__/proof-landing.test.ts` covers the server-rendered document states and the disclaimers beside them.

No customer logos, testimonials, callback metrics, or ATS guarantees were added. The score is explicitly labelled a sample match, and the parse/compile panels are labelled illustrative.
