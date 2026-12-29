# Skill catalog

Curated, version-controlled skills live in `skills/`. CLI-installed skills live in
`.agents/skills/` (tracked too). Both directories are loaded
automatically via `SkillsCapability(directories=["skills", ".agents/skills"], auto_reload=True)`.

kevinton writes new skills into `skills/` after real conversation turns.

Each skill's purpose is the `description` in its own `SKILL.md` frontmatter; `list_skills` shows them all.

If `no-ai-slop`, `talk-like-a-human-not-a-bot`, `find-skills` or `fusion-skill-authoring` get reinstalled through
the skills CLI, delete them again: the system prompt's writing-style section and `manage-skills` already cover them.
