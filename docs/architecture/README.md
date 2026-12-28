# docs/architecture

The solution architect's documents of record. **These describe the shape of
the system. They do not approve anything** — the owner-approved documents are
[the agentic MVP contract](security/agentic-mvp-contract-2026-11-03.md) and
[the search-boundary threat model](security/threat-model-2026-11-02-the-search-boundary.md),
and where this directory and the contract differ, the contract governs.

| Document | What it is | Status |
| --- | --- | --- |
| [ADR-0001](ADR-0001-the-architecture-record-and-the-codex-drafts.md) | What became of four uncommitted Codex drafts: two adopted, one half-adopted, one parked | Accepted by the architect, 2026-11-04 |
| [ADR-0002](ADR-0002-the-wheel-this-project-builds-is-broken.md) | The built wheel cannot import its own dataset exporter, and what that does to the package move | **Proposed — awaiting the owner's choice of option** |
| [ADR-0003](ADR-0003-the-two-mains.md) | What is on each of the two `main`s (`origin` 3c76fd2, `organization` 5005039), measured: redundant, complementary and contradictory by file; the cross-run test matrix; the carry-over inventory | **Accepted — option A (G canonical), owner ruling 2026-11-22.** Its endpoint, holdout and `securefs.py` questions are still the owner's |
| [system-overview.md](system-overview.md) | Data flow, components, trust boundaries, the served model's identity | Current at `ae5cd95` |
| [security-and-ethics.md](security-and-ethics.md) | Evidence ledger, licensing and provenance inventory, what is missing before a pilot | Current at `ae5cd95` |
| [review-evidence-rules.md](review-evidence-rules.md) | Rules E1 to E10 for AI code reviews and the script that checks a review against the reviewed git range | Proposed by SAE 07, 2026-12-28; not wired into a hook or CI |
| [repository map, 2026-11-04](../history/repository-map-2026-11-04.md) | What each path was for at that date | History; the current index is [ARCHITECTURE.md](../../ARCHITECTURE.md) |
| [security/](security/) | The owner-approved security design: [the agentic MVP contract](security/agentic-mvp-contract-2026-11-03.md), [the search-boundary threat model](security/threat-model-2026-11-02-the-search-boundary.md) and the two amendment proposals the contract links to ([endpoint](security/proposed-contract-amendment-endpoint-2026-11-22.md), [seventh tool](security/proposed-contract-amendment-seventh-tool-2026-11-25.md)) | Approved; the contract governs where documents differ |

## The rules these documents are held to

- **A figure without a run behind it does not go in.** Every number here says
  what measured it and at which commit.
- **Each document ends by saying what it failed to prove.** A design document
  that does not is a story.
- **An ADR records one decision**, its measurement, the options with their
  costs, and the role that would carry each out. Decisions that change scope,
  risk, or anything hard to undo are **proposed here and approved by the
  owner**, never self-approved.
- **Figures go stale.** Re-measure before quoting one that is more than a few
  days old.
