<!-- GENERATED FILE — do not edit by hand. Source: plugins/mbg-analog/.codex-plugin/plugin.json and .agents/plugins/marketplace.json (see .ai/manifest.json). Regenerate with: python3 scripts/sync_agent_tools.py -->

# Generated Codex plugin files

`plugin.json` in this directory, and `../../../.agents/plugins/marketplace.json`,
are generated from `.ai/manifest.json` by `python3 scripts/sync_agent_tools.py`.

They deliberately carry no `$generated` marker key: Codex's plugin
ingestion validator (`plugin-creator/scripts/validate_plugin.py`) rejects
any top-level `plugin.json` key outside its fixed allow-list, so an
injected marker fails validation. This file exists only to record that
provenance for humans; the sync script itself identifies both files by
their fixed path, not by content.

Do not edit `plugin.json` or `marketplace.json` by hand — edit
`.ai/manifest.json` and re-run the sync command instead.
