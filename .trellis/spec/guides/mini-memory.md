# Mini-Trellis Memory Layer

> SessionStart orients from journal, spec indexes, and research. It does not create or drive tasks.

## Installed project hosts

Project-local wiring in `D:/pa` was extended on 2026-12-07 using the existing **mini-trellis 0.4.2** CLI. Official source: [Tiger-zzZ/mini-trellis](https://github.com/Tiger-zzZ/mini-trellis); the GitHub README and agent setup guide were checked. The latest npm release was 0.4.5 at lookup time; this operation added hosts without upgrading the existing Codex/shared assets or the global CLI.

| Host | Project assets | Recording entry |
|---|---|---|
| Codex | Existing `.codex/hooks.json`, `.codex/config.toml`, `.codex/hooks/`, shared `.agents/skills/`; preserved byte-for-byte | `$mini-trellis-remember` |
| Claude Code | `.claude/settings.json` SessionStart for `startup` / `clear` / `compact`, `.claude/hooks/session-start.py`, `.claude/commands/mini-trellis/remember.md`, `.claude/skills/` | `/mini-trellis:remember` |
| Pi | `.pi/settings.json`, `.pi/extensions/mini-trellis/index.ts`, `.pi/prompts/mini-trellis-remember.md`, existing shared `.agents/skills/` | `/mini-trellis-remember` |
| Google Antigravity (`agy`) | `.agents/hooks.json` SessionStart, `.agents/hooks/mini-trellis/session-start.py`, existing shared `.agents/skills/` | `/mini-trellis-remember` (or `mini-trellis-remember` skill) |

The incremental install commands, run at the project root, were:

```bash
mini-trellis init --claude --pi -y
mini-trellis init --antigravity -y --skip-existing
mini-trellis platforms --json
mini-trellis doctor
mini-trellis refresh --claude --pi --antigravity --dry-run
```

All four hosts are detected and `doctor` passes. Pre/post SHA-256 checks confirmed protected files unchanged, including Codex, Claude, Pi, shared scripts/skills, the existing journal and developer identity, `AGENTS.md`, `CLAUDE.md`, and `.claude/settings.local.json` permissions. No model/provider configuration, global host trust, commit, or push was changed.

Verification is deliberately layered: Claude `startup` / `clear` / `compact` callbacks emitted valid, bounded SessionStart JSON with the expected journal and command in synthetic checks; Pi's module loaded and its callback preserved the base prompt, added the journal, avoided duplicate context, and skipped child agents; Antigravity's `.agents/hooks/mini-trellis/session-start.py` emitted valid `injectSteps` JSON (1539 chars with `journal-1.md`) in a synthetic check (synthetic runtime receipts removed afterwards). These checks did **not** create real-host execution receipts or send model requests. Open a new Claude session and review any hook prompt; use `/reload` or a fresh Pi launch from `D:/pa`; check `/hooks` in `agy` (or Customizations in the desktop host) and start a new session to confirm live loading. Existing Codex host trust is left alone.

These are development-host memory integrations, independent of the PA application's WSL/Windows task CLI routing.

## Layers

| Layer | Path | Role |
|-------|------|------|
| Journal | `.trellis/workspace/<dev>/journal-*.md` | Per-developer session notes |
| Research | `.trellis/research/<topic>.md` | Topic inbox. `README.md` is not a topic |
| Spec | `.trellis/spec/**/index.md`, then linked files | Durable contracts. Short markdown |
| Recall | `mini-trellis mem recall "<query>"` | Project Markdown and cross-session dialogue |

## SessionStart contract

- Deliver a short memory entry and the active journal path; do not enumerate research topics or inject their bodies.
- Retrieve relevant rules and research on demand with `mini-trellis mem recall "<query>"`. Use `mini-trellis mem read "<ref>"` only when excerpts lack necessary context or conditions.
- Archived research remains searchable and is marked archived; it is not injected at startup.
- A note can declare successor lineage with front matter or a short preamble mark (`status: superseded` and/or `superseded_by: <repo-relative.md>`). A short chain is followed to the last current note inside the same document sources; recall can include one short excerpt of that note, and `mem read` shows the same path without its body. A missing, escaping, self, cyclic, or too-long target is reported and not treated as the current rule. Nested metadata, one edited section, a newer mtime, or a nearby source edit does not mark the whole note historical.
- After compact, restore the short entry and remember any confirmed conclusions that have not been saved.

## Remember

When the user confirms or corrects a project rule, use remember even without an explicit “remember” request, unless they ask not to save. Record future policy as agreed, not implemented. Finish the authorized update in one turn: update the document that already owns the rule, compare the saved section once, then record and verify its journal link. Reuse returned contents while unchanged. Existing README/docs/research/spec topics are valid homes; confirmation alone does not require a second copy in spec.

Keep conditions with their rules: “when X, do not Y” must not become “never Y.” Unconfirmed scope, exceptions, and implementation choices stay open or are labeled as inference, not added to the contract.

```bash
python3 ./.trellis/scripts/add_session.py \
  --title "Short title" \
  --commit - \
  --summary "What happened, what was decided, what to reuse" \
  --topic .trellis/research/example.md
```

Use the actual topic path; omit `--topic` for a handoff without a topic. The script writes journal/index and a relative topic link; it does not edit the topic. Verify the files before reporting completion. Skip ordinary changes and unconfirmed ideas. New notes follow the discussion language; updates keep the original document's language.

For a verified memory-only update, use one short sentence with actual topic and journal Markdown links; include them briefly with the result of a larger development request. Expand for a conflict or partial completion. A saved record does not establish that development or tests succeeded. A failed index update keeps the journal: repair the reported structure and retry the same command. Same-checkout recording is serialized; separate worktrees and direct topic edits still need conflict review.

When implementation changes make an existing README/docs/spec/research description stale, update the affected section and implementation status in the same development turn. This maintenance needs no separate remember request or new journal entry. Questions, reviews, ordinary edits and unconfirmed proposals need no memory report.

When promoting a boundary into `.trellis/spec/`, link it from the matching `index.md` and replace the old current-rule body with a short source/status link. Keep distinct research and history. Cold research can move into `.trellis/research/archive/`. When a whole note is replaced, leave a superseded mark on the old note pointing at the new path instead of deleting history:

```markdown
---
status: superseded
superseded_by: .trellis/research/new-topic.md
---
```
