---
name: critical-net-router
description: RAG-backed. Plan and optionally commit one bounded critical-net or differential-pair route in DipTrace with explicit rules and post-checks. Use for one named critical net or differential pair, explicit routing constraints, and a reviewable route plan; «разведи критическую цепь», «разведи диффпару». Use when the user says “Route this explicitly named critical PCB net.”
---

Read [runtime access](../shared/runtime.md) before choosing between explicit-path
MCP, a live bridge session, and native/headless CLI. Their availability is separate.

# Critical-net router

RAG: **engineering memory by default** — [shared workflow](../shared/rag.md).
Consult routing/return-path and transmission-line material before choosing constraints;
use DipTrace PCB courses for implementation and verify the actual route.

Route an explicitly named scope. The local router is deterministic bounded 45-degree A*, not
push-and-shove.
Use public `tools/list` for exact callable names and `get_capabilities` for document/configured
feature availability.

## Workflow

1. Call `diptrace_status`, `get_capabilities`, and `get_document_info`; require a PCB and freeze the
   SHA-256.
2. Read `get_design_rules`, `list_unrouted_connections`, and `analyze_routing_congestion`. Require
   concrete endpoints, allowed layers, via policy, and net or pair identity.
3. For one connection use `route_connection`; for exported ratlines use `route_net`. For a real
   pair use `plan_diff_pair_route` or `route_diff_pair`; never route the two legs independently.
4. Omit clearance only to resolve the document DRC TraceToTrace rule. An explicit caller value is
   millimetres and must be named in the report.
5. Prefer `plan_route_nets` plus `apply_plan` for a reviewable plan. Inspect SVG/JSON, then
   validate and use an `expected_sha256` commit within the already authorized routing scope.
   A request for a plan alone never authorizes committing it.
6. Run `run_review(profile="drc_basic")` and `run_review(profile="connectivity")`; rollback only this session's failed changes with
   a current hash guard. For a routed pair, also read `analyze_differential_pair` and
   `validate_differential_pair` (measured skew, coupling and exported pair rules). When native
   validation is in scope, use the headless PCB acceptance workflow; offline DRC does not
   invoke the real editor.
7. Emit [`../shared/result.schema.json`](../shared/result.schema.json).

## Quantitative boundaries

- One local route plan accepts at most 20 connections.
- `route_connection` defaults to zero vias, a 3.0 detour factor, and at most 100,000 search nodes.
- Multi-route rip-up/retry defaults to four attempts; this remains bounded local retry, not
  push-and-shove.
- A transaction accepts at most 100 operations and 50 000 conservatively counted affected
  objects/elements; this can be fewer than 500 unique physical objects.

The limits and defaults are implemented in
[`server_runtime.py`](https://github.com/fireostendere/mcp_diptrace/blob/d27f33e9013c6d87cf9c5478bf91f42a1ad9afa9/src/diptrace_mcp/server_runtime.py),
[`services/routing.py`](https://github.com/fireostendere/mcp_diptrace/blob/d27f33e9013c6d87cf9c5478bf91f42a1ad9afa9/src/diptrace_mcp/services/routing.py),
[`routing.py`](https://github.com/fireostendere/mcp_diptrace/blob/d27f33e9013c6d87cf9c5478bf91f42a1ad9afa9/src/diptrace_mcp/routing.py),
and
[`write_limits.py`](https://github.com/fireostendere/mcp_diptrace/blob/d27f33e9013c6d87cf9c5478bf91f42a1ad9afa9/src/diptrace_mcp/write_limits.py).
Runtime capabilities win.

## Length matching in a pair

When one line of a pair must be made longer, add the length as rounded bumps, never as kinked jogs:

- A bump is three arcs of one radius (out, over the top, in again); the copper has no corner.
- A bump is no higher than 3 x the trace width, and its parallel parts are 3 x the width apart,
  middle to middle. So the radius is 1.5 x the width, and one bump adds at most 0.57 x 3 W.
  A larger difference takes several equal bumps side by side.
- The bumps stand where the difference arises (at the turn or the pads that caused it), on the
  line that is short, and point away from the other line.
- DipTrace stores an arc as a trace point with `Arc="Y"` at the arc's middle. Stop if the planned
  rewrite cannot keep such points (see Refusals).

Source: RAG, "High-Speed Signal Integrity: Controlled Impedance, Differential Pairs ...",
section 2.3 "Serpentine Jog Tuning Geometry Rules"; owner's review of the fixture Rev I board,
2026-12-15. A working generator is `wave()` and `bumps_at()` in the fixture project's
`verification/revI-pcb-lands-20261201/preroute.py`. After the edit read
`validate_differential_pair`; makePCB's PCB-DIFFPAIR measures arcs by their length.

## Refusals

- Stop when pad endpoints, layer span, applicable clearance, or allowed via style is unresolved.
- Stop when an existing route contains arcs or jumpers that the requested rewrite cannot preserve.
- Do not describe congestion score as calibrated engineering risk.
- Do not use the external autorouter unless its DSN/SES geometry and job provenance gates succeed.

Search ranking is `heuristic`; exact rules, route geometry, preview, and post-checks are `document`.
