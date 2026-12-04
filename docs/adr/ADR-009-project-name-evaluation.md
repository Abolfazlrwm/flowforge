# ADR-009: Project Name — Evaluation of Alternatives

**Date:** 2026-10-19
**Status:** Accepted — the name is kept
**Supersedes:** none

## Context

The project is named **FlowForge**, and the name is heavily conflicted:

- npm `flowforge` is reserved by another account (published then unpublished in
  2021), so publishing is blocked.
- PyPI `flow-forge` is taken (MIT, "Development Status :: 1 - Planning").
- 12+ GitHub repositories use the name, three of them above 100 stars.
- A venture-funded company named FlowForge (founded 2021-04-02, US, $2.7M seed)
  built a Node-RED DevOps platform and later rebranded to **FlowFuse**.
- `flowforgesoft.com` is an active commercial product.

The evaluation was run under an explicit rule: assess up to five *distinctive*
candidates (generic "X-Forge" and "Flow-X" patterns excluded); adopt one only if
it is **clearly clean on PyPI + GitHub + web**; otherwise keep FlowForge.

## Options evaluated

Five distinctive, non-generic candidates were chosen for their thematic fit
(controlled flow, fleets of workers, load-bearing connections):

| Candidate | Rationale for shortlisting |
|-----------|----------------------------|
| Penstock | A penstock is the conduit that regulates water flow into a turbine — precise metaphor for controlled task dispatch |
| Bowline | A knot that holds under load yet unties cleanly — resilience and graceful shutdown |
| Flotilla | A group of small vessels operating together — a fleet of workers |
| Weir | A low dam that regulates flow over a channel — scheduling and back-pressure |
| Halyard | The rope used to raise and lower a sail — coordination of distributed parts |

## Measurements (2026-10-19)

Registry results, queried directly from the PyPI JSON API, the npm registry and
the crates.io API:

| Candidate | PyPI | npm | crates.io |
|-----------|------|-----|-----------|
| penstock | **TAKEN** 0.1.0 (Josh Puglielli) | **TAKEN** (9 versions) | **TAKEN** 0.1.1, 41 downloads |
| bowline | **TAKEN** 0.2.2 (Marco Gancitano) | **TAKEN** (4 versions) | free |
| flotilla | **TAKEN** 0.3.2 (olgabot) | **TAKEN** (13 versions) | **TAKEN** 0.1.0, 729 downloads |
| weir | **TAKEN** 0.4.0 (Stephen Drake) | **TAKEN** (11 versions) | **TAKEN** 0.0.0, 25 downloads |
| halyard | **TAKEN** 0.2.12 | **TAKEN** (0 versions) | **TAKEN** 0.1.0, 41 downloads |

GitHub repository-name matches (`gh api search/repositories?q=<name>+in:name`,
sorted by stars):

| Candidate | Repos matching name | Top result |
|-----------|--------------------:|------------|
| penstock | 33 | `athoune/go-penstock` (3★) |
| bowline | 55 | `maccman/bowline` (632★) |
| flotilla | 404 | `tylertread/Flotilla` (238★), `stitchfix/flotilla-os` (195★) |
| weir | 7 978 | `GrrrDog/weird_proxies` (1 891★) — substring matches dominate |
| halyard | 220 | `spinnaker/halyard` (316★), a real Spinnaker configuration tool |

## Decision

**Keep the name FlowForge.**

Every candidate is already registered on PyPI. The rule adopted for this
evaluation requires a candidate to be clearly clean on PyPI **and** GitHub
**and** the web; none qualifies, so the fallback branch applies.

## Consequences

- The Python distribution name remains `flowforge`; the import package remains
  `flowforge`.
- Publishing to npm under the name `flowforge` remains **impossible** without
  acquiring the name from its current holder.
- Publishing to PyPI as `flowforge` remains possible (the slot is free), but
  `flow-forge` is already occupied by an unrelated project.
- The GitHub repository stays `Abolfazlrwm/flowforge`.
- The registry conflicts are summarised in the README's "Packaging and the name"
  section and the trade-off is listed in
  [known limitations](../architecture/limitations.md).

## Alternatives considered

- **Adopt a candidate anyway.** Rejected: each is taken on PyPI, which is the
  distribution channel that matters most for a Python library, and several also
  collide with well-known GitHub projects (Spinnaker Halyard, Flotilla OS).
- **Coined name (e.g. a nonsense word).** Not evaluated: the search was
  restricted to five distinctive-but-meaningful candidates. A coined name
  remains the strongest option if the project ever needs a trademark.
- **Rename to TaskForge.** Rejected: an earlier attempt was renamed without a
  recorded decision and was reverted; the name stayed FlowForge pending this
  evaluation.
