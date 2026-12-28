# PR-2B delivery checklist

- [x] Wire per-intent keys and persist only scoped metadata before dispatch.
- [x] Reconcile by receipt and acknowledge a complete OFF snapshot only after render.
- [x] Keep ON join summary, older-clock guards, feed cursor and 5-second poll intact.
- [ ] Confirm browser recovery, coalescing, render/checkpoint ordering, and legacy pins.
- [ ] Record focused pytest, Ruff, JavaScript syntax and repository quality-gate evidence.
