# ADR-0001: Record architecture decisions

* **Status:** Accepted
* **Date:** 2026-11-24
* **References:** Phase 0 report §8, P0-01

## Context

The SRS (v1.0 + Annex C) and the Phase 0 decisions (P0-01..P0-09) fix the product scope, but many
technical choices are made during implementation. Some of them deviate from the SRS (for example
ADR-0003). Without a written record, a later phase may undo a decision without knowing why it was
made.

## Decision

Every significant technical decision goes into `docs/adr/NNNN-title.md`, using the template in
`0000-template.md`. A decision that deviates from the SRS must say so explicitly and name the
affected SRS sections. Accepted ADRs are not rewritten; a new ADR supersedes the old one.

## Consequences

* Reviewers can trace each structural choice to its reason.
* Small overhead for every decision. Trivial or easily reversible choices do not need an ADR.
