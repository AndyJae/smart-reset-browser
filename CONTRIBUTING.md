# Contributing to smart-reset-browser

## What contributions are welcome

- **New camera models** — the most valuable contribution
- Bug fixes for existing reset sequences
- Improved network discovery
- Documentation corrections

Developers are encouraged to contribute new ideas and actively help shape the direction of the project.

---

## Adding a camera model

### Panasonic

1. Copy `camera_plugins/panasonic/aw_ue80.py` as a starting point (AW-series) or `camera_plugins/panasonic/ak_ub300.py` (AK-series)
2. Name the file with the matching prefix: `aw_<model>.py` or `ak_<model>.py` — the loader filters by prefix
3. Set `CAMERA_ID`, `DISPLAY_NAME`, and `PROTOCOL = "panasonic"`
4. Define `RESET_COMMANDS` — ordered list of CGI commands, verified against the camera's official interface-specification PDF in `docs/specs/` (add the PDF there if it's not already present) — don't copy a command from a sibling model's module without confirming it's actually documented for *this* one too
5. Define `UI_BUTTONS`, `UI_DROPDOWNS`, `UI_LAYOUT` for the controls panel
6. Add `CAMERA_ID_ALIASES` if the camera responds with multiple model strings
7. Test against real hardware. For an early sanity check before hardware is
   available, [Panasonic_PTZ_Emulator](https://github.com/AndyJae/Panasonic_PTZ_Emulator)
   is a shared Panasonic CGI camera emulator built for this project and
   [X-Touch_PTZ_Control](https://github.com/AndyJae/X-Touch_PTZ_Control) — it
   doesn't replace the real-hardware requirement below, it just catches
   obviously wrong command shapes earlier. If you add a new command, add it to
   the emulator's model catalog too, so it stays in sync

### BirdDog

1. Copy `camera_plugins/birddog/p200.py` as a starting point
2. Same structure — REST/JSON instead of CGI; API port is 8080
3. Verify against the BirdDog REST API documentation for your model

---

## What you need to test

- Connect, Reset, and all feature toggles must work on real hardware
- Pull requests without hardware testing are accepted as **"untested"**
  and merged with a warning comment in the module header

---

## Pull request checklist

- [ ] One camera model per PR
- [ ] `DISPLAY_NAME` matches the official product name exactly
- [ ] No changes outside `camera_plugins/` unless discussed first in an issue
- [ ] Tested on real hardware — state this in the PR description

---

## Questions

Open an issue or contact [support@medien-support.com](mailto:support@medien-support.com).
