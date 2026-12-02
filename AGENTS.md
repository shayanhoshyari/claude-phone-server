# claude-phone-server development notes

- `DESIGN.md` is the source of truth: change it first, then the code in `scripts/claude_phone_server.py`, then `SKILL.md`, which links to it instead of repeating it.
- New work starts as a plan in `plans/NN-slug.md`, numbered after the last one in `plans/` or `plans/archive/`. Once done, it gets a short status line at the top and moves to `plans/archive/`, which search and `md-viewer` checks skip. Live files never link into `archive/`.
- This folder is mirrored to the public repo `shayanhoshyari/claude-phone-server` by `make publish`, without `plans/` and `scripts/publish.py`; xiaoverse is the source of truth. Keep everything else here safe to publish: no personal names, paths or details.
- `README.md` copies the ui drawing from `DESIGN.md`; keep the two identical.
