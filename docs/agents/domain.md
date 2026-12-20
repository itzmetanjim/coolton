# Domain Docs

How engineering skills should consume this repo's domain documentation when exploring the codebase.

## Before exploring, read these

- **`CONTEXT.md`** at the repo root, or
- **`CONTEXT-MAP.md`** at the repo root if it exists: it points at one `CONTEXT.md` per context. Read each one relevant to the topic.
- **`docs/adr/`**: read ADRs that touch the area you're about to work in. In multi-context repos, also check context-scoped ADR directories.

If any of these files don't exist, proceed silently. Don't flag their absence or suggest creating them upfront; domain docs are created lazily when terminology or decisions are resolved.

## File structure

This is currently a single-context repo:

```text
/
├── CONTEXT.md
└── docs/adr/
```

If the repo later becomes a genuine multi-context monorepo, add a root `CONTEXT-MAP.md` pointing to each context's `CONTEXT.md`; keep system-wide ADRs in `docs/adr/` and context-specific ADRs alongside their context.

## Use the glossary's vocabulary

When output names a domain concept (in an issue title, proposal, hypothesis, or test), use the term defined in `CONTEXT.md`. Don't drift to synonyms the glossary explicitly avoids.

If the concept isn't in the glossary, reconsider whether it is genuinely used in the repo or record the vocabulary gap for domain modeling.

## Flag ADR conflicts

If an output contradicts an existing ADR, surface it explicitly rather than silently overriding it.
