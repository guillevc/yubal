# Domain Docs

How engineering skills should consume this repo's domain documentation.

## Before exploring, read these

- `GLOSSARY.md` at the repo root, or `GLOSSARY-MAP.md` if it exists. In a multi-context layout, read the glossary for each relevant context.
- `docs/adr/` for decisions relevant to the area. In multi-context repos, also check context-scoped ADRs.

If these files do not exist, proceed silently. The domain-modeling skill creates them when terms or decisions are resolved.

## File structure

This repo uses a single-context layout:

- `/GLOSSARY.md`
- `/docs/adr/`

## Use the glossary's vocabulary

Use domain terms as defined in the glossary. If a needed term is missing, note the gap for domain modeling.

## Flag ADR conflicts

Surface conflicts with existing ADRs instead of silently overriding them.
