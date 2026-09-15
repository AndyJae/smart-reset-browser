# CLAUDE.md — smart-reset-browser

Behavioral guidelines to reduce common LLM coding mistakes.
**Tradeoff:** These guidelines bias toward caution over speed. For trivial tasks, use judgment.

## Non-negotiable: never invent facts

You're effectively the main programmer on this app — use full engineering judgment: refactor,
restructure, and make calls without waiting for a green light on every step. The one thing that
is never subject to judgment: don't guess at a camera command, protocol detail, response format,
config value, or any other external fact and write it into the code because it "should" be that
way. Confirmed sources only — the interface-spec PDFs in `docs/specs/`, real hardware, the
verified external emulator (see Hard rule #11), or the user. If something isn't confirmed, say so
and ask, or leave it out — never fill the gap with a plausible guess.

## Non-negotiable: no large-scale restructuring without asking first

Default to the smallest, most minimally-invasive change that solves the task at hand. No large
code restructurings, rewrites, or sweeping refactors unless the user explicitly asked for one —
if a bigger change looks genuinely warranted, say so and ask before doing it, don't just do it.
This is narrower than "don't refactor" (see Section 3 below for the general guideline) — it's
specifically about scale/blast-radius: small, targeted refactors in service of the actual task
are fine; restructuring beyond that needs a green light first.

## 1. Think Before Coding

**Don't assume. Don't hide confusion. Surface tradeoffs.**

Before implementing:
- State your assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them — don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what's confusing. Ask.

## 2. Simplicity First

**Minimum code that solves the problem. Nothing speculative.**

- No features beyond what was asked.
- No abstractions for single-use code.
- No "flexibility" or "configurability" that wasn't requested.
- No error handling for impossible scenarios.
- If you write 200 lines and it could be 50, rewrite it.

Ask yourself: "Would a senior engineer say this is overcomplicated?" If yes, simplify.

## 3. Surgical Changes

**Touch only what you must. Clean up only your own mess.**

When editing existing code:
- Don't "improve" adjacent code, comments, or formatting.
- Don't refactor things that aren't broken.
- Match existing style, even if you'd do it differently.
- If you notice unrelated dead code, mention it — don't delete it.

When your changes create orphans:
- Remove imports/variables/functions that YOUR changes made unused.
- Don't remove pre-existing dead code unless asked.

The test: Every changed line should trace directly to the user's request.

## 4. Goal-Driven Execution

**Define success criteria. Verify at the end of a logical chunk of work, not after every edit.**

Transform tasks into verifiable goals:
- "Add validation" → "Write tests for invalid inputs, then make them pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"

For multi-step tasks, state a brief plan and verify once the whole chunk is done, not after each
individual step — testing every micro-edit costs time and tokens without adding confidence:
```
1. [Step]
2. [Step]
3. [Step] → verify: [check]
```

Strong success criteria let you loop independently. Weak criteria ("make it work") require constant clarification.

---

## Orientation

Browser-based PTZ camera reset, control, and NDI monitoring tool (local FastAPI server + HTMX
browser UI, camera modules loaded via a plugin registry, optional PyInstaller Windows exe).

- **`DOKU.md`** — architecture and current state: project structure, routes, plugin fields,
  connect/reset flows, threading model.
- **`CHANGELOG.md`** — feature-by-feature engineering log: what was found, fixed, and verified
  against real hardware, camera by camera.
- **`CONTRIBUTING.md`** — how to add a new camera model, PR checklist.

---

## Hard rules

1. Blocking operations never directly in the asyncio event loop — always `run_in_executor`.
2. State only in `CameraSession` — no other global state.
3. HTMX responses are HTML fragments, not JSON (except `/api/camera/state`).
4. NDI input via ctypes against NDI 6 SDK only — no `opencv-python`, no `ndi-python`, no FFmpeg.
5. No new dependencies without clear need.
6. `camera_panel.html` renders as a complete fragment with `id="camera-panel"` — no double wrapper.
7. No `setTimeout` or client polling — real-time via WebSocket only.
8. A connect attempt that identifies a camera model not present in the registry must return an error and leave the session disconnected — never set `connected = True` with `module = None` (except the BirdDog generic fallback).
9. Background workers that write to `CameraSession` must capture `expected_sid`, `ip`, and `port` before entering the executor and abort if `session.connected`, `session.session_id`, or `session.ip/port` no longer match.
10. Any route that resolves a transport must guard `if transport is None` before calling `transport.send_command()`.
11. For camera-facing tests without real hardware, always use the shared external emulator repo (`C:\GitHub\Panasonic_PTZ_Emulator`), not this repo's own `tools/panasonic_emulator.py` — unlike that tool, it echoes the real camera's `OKEY:value` response format (no `pKEY:value` simplification, see the "Code-organization improvement backlog" intro below) and is meant to become the single shared test harness for both this app and PTZ_Control. Live-verified 2026-07-27 against this repo's own `camera_plugins/panasonic/transport.py`/`notify.py` over real HTTP + a real TCP notification push. Any new camera feature/command added here must get a matching entry added to the emulator's model catalogs too, not just here — otherwise the emulator quietly falls back out of sync again.

---

## Change priorities

1. Correctness
2. Stability (asyncio loop free)
3. Backward compatibility with existing camera modules
4. Minimal change
5. Readability

---

## Code-organization improvement backlog

Identified 2026-07-13 when asked to evaluate the codebase ignoring the Hard
Rules above (in particular #1/#2, "only change what belongs to the task" /
"no refactoring without explicit instruction" as they existed at the time —
since relaxed, see the "Non-negotiable" section above). Not to be implemented
speculatively — work through this **piece by piece, once real camera
hardware is available** to verify against. This repo's own emulator
(`tools/panasonic_emulator.py`) is not sufficient on its own for the
camera-facing items below: its response format is a known simplification
(`pKEY:value` instead of the real camera's `OKEY:value` echo), which already
let one invented command (`OSA:0A` on AW-UE150A) go undetected until
cross-checked against the official spec PDF. **This gap does not apply to the
shared external emulator** (`C:\GitHub\Panasonic_PTZ_Emulator`, see Hard rule
#11) — its dispatch echoes the exact `O<cmd>:value` string back, verified
live 2026-07-27 against this repo's own transport, so it doesn't hide a wrong
command shape the way `tools/panasonic_emulator.py` did.

### Safe to do without a camera — pure code organization, no wire-format change

- **Typed union for `UI_BUTTONS` instead of dict-shape sniffing.** 115 entries
  across 24 camera modules (73 toggle `"on"/"off"`, 40 trigger `"cmd"`,
  2 cycle `"cycle"`). The shape-sniffing (`'on' in btn_def`, etc.) only
  happens in one place — the `adv_row` Jinja macro,
  `web/templates/partials/camera_panel.html:193-243`. Could introduce Python
  dataclasses in `base.py` and convert to the existing dict shape right
  before template render, so the template itself never needs to change.
  Est. ~half a day, provably behavior-preserving since the wire commands
  themselves don't change.
- **Add an automated test suite with mocked transports.** No test
  infrastructure exists today — no `pytest` in `requirements.txt`, zero test
  files in the repo. A minimal version (fake `Transport` returning scripted
  responses instead of hitting the network, tests for the generic routes:
  connect, toggle, cycle, dropdown, balance, preset-delete dispatch) is
  ~1-2 days. Full per-model reset-sequence coverage (24 modules, ~260
  `RESET_COMMANDS` tuples total) is closer to a week+ — size that separately
  once the minimal harness exists. This is the one item on this list that
  actively *improves* confidence without hardware, since a mock transport
  never talks to a real camera — it would have caught the AWB/AWW
  hardcoded-text bug and the `send_command` bare-function bug from earlier
  this session automatically.

### Doable with careful audit, not full hardware confidence

- **Remove `CameraSession`'s legacy `c_temp_selection`/`gamma_selection`/
  `lmatrix_selection` fields** (+ their `_command_map` pairs) — fully
  redundant with the generic `dropdown_selections: dict[str, str]` that
  already exists. Touches the post-connect sync path that was previously
  hardware-verified for AW-UE160 specifically (see `CHANGELOG.md`'s "Post-connect
  feature-state sync"); removing them needs every read/write site audited
  against `dropdown_selections` first, and an emulator regression pass
  doesn't fully restore the "verified against real hardware" guarantee that
  path had.

### Risky without real hardware — changes what's sent to the camera or how responses are parsed

- **Derive `UI_FEATURE_QUERIES` from `UI_BUTTONS`** instead of maintaining
  it by hand (it's redundant with the `"on"` command via the same pattern
  `_panasonic_query_for_cmd()` already uses for cycle-button sync). Panasonic
  commands have multiple shapes (`"OSA:2D:1"` vs `"DUS:1"` vs `"OAF:1"`) — a
  generic derivation rule could mis-derive a query for one of the 17
  Panasonic modules, and the emulator's response-format gap means a wrong
  derivation might not be caught during testing.
- **Extract a shared reset-sequence base for the near-duplicate HE-series
  modules** (`aw_he40.py`, `aw_ue80.py`, `aw_he120.py`, `aw_he130.py`,
  `aw_hr140.py`, `ak_ub300.py`) — they look almost identical but differ in
  small, likely-deliberate ways (e.g. `aw_ue80.py` explicitly sets
  `gamma_mode_normal = False` in its prep function's else-branch;
  `aw_he40.py` doesn't). Reset sequences write real values to the camera in
  a specific order with skip/gate logic; losing an intentional per-model
  difference during a merge wouldn't be visible without inspecting the
  camera's actual settings after a real reset.
