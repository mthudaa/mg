# README artwork

Original conceptual workflow artwork for MG, using a silicon-inspired grid,
cyan/amber traces, a guarded-chip motif, and a moving feedback signal. This is
an illustration, not a GDS rendering or evidence of a verification result.

- `mg-flow.gif`: 60-frame, six-second looping animation.
- `mg-flow.png`: static alternative for readers who prefer no motion.

Regenerate from the repository root, or invoke the script by its full path:

```bash
.venv/bin/python scripts/maintenance/render_readme_assets.py
```

The renderer uses Pillow and matplotlib's bundled DejaVu fonts. It makes no
network requests, model calls or EDA runs. Source artwork is covered by the
repository's Apache 2.0 license. The illustrations are intentional documentation
assets; execution logs remain under ignored `.ai-memory/logs/`.
