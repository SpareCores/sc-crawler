# Summary

<!-- In your own words: what this PR changes, and what the reviewer should focus on. -->

# Details

<!-- Optional: a longer description, e.g. an AI-generated overview. Mark AI-generated text, e.g. "From AI:". -->

# Checks

<!--
Tick only what was done. Leave a check that starts with "If …" unticked when its
condition doesn't hold. Where a line lists options below it, tick the ones you did.
Explain any other unticked check in the description.
The AI review and reading checks can't be skipped: without them, the PR isn't ready for review.
-->

AI review:

- [ ] If an AI session implemented the change: ran an AI review in that session
- [ ] Ran an AI review in a fresh session or a subagent, without the implementing session's context
- [ ] Read every changed line myself

Manual testing:

- If the change affects the crawl or the data, ran `sc-crawler pull` locally for:
  - [ ] the affected vendors and records only (`--include-vendor`, `--include-records`)
  - [ ] all vendors and records
- [ ] If the data changed: compared the result with the previous data (e.g. `sc-crawler dump` and `diff -r` against the `data/` folder of `sc-data-dumps`)
- If the data changed, checked the changed values against the vendors' own pages or APIs with:
  - [ ] spot checks
  - [ ] a review of every changed value
- [ ] If the data changed a lot: attached or linked the output of an example run (e.g. the SQLite file or the dump diff), so the reviewer can spot-check it
- [ ] If the change affects `sc-crawler sync`: ran it twice in a row with the same source and target, and the second run reported no new, updated or deleted rows
- [ ] If the change affects other CLI commands (e.g. `copy`, `dump`, `hash`): ran them on a local database and checked the output
- [ ] If `__version__` changed, even for a patch release that only adds a field: tested `sc-keeper` with this crawler version, its tests pass and the API serves the data

Database:

- [ ] If the database schema changed: added an Alembic migration following `src/sc_crawler/alembic/README.md`, and noted in the description that the PR waits for the coordinated production rollout
- If the database schema changed, tested the migration on:
  - [ ] SQLite
  - [ ] PostgreSQL
  - [ ] a PostgreSQL clone of the production database, followed by `sc-crawler pull`
- [ ] If the database schema changed: attached or linked the SQL of the offline PostgreSQL migration (`sc-crawler schemas upgrade --connection-string postgresql://… --scd --sql --revision <prod revision>:heads`), to be applied on the production database

Documentation:

- [ ] If users of the package, the schema or the data notice the change: updated `CHANGELOG.md` following `.agents/changelog.md`
- [ ] If the change needs a new minor or major version (e.g. new columns, breaking changes): bumped `__version__` in `src/sc_crawler/__init__.py`, and the changelog entries are under the matching `## vX.Y.x (DEVELOPMENT)` heading
- [ ] If fields, CLI commands or the vendor workflow changed: updated the field descriptions, `docs/` and `docs/add_vendor.md` as needed
- [ ] If `docs/`, `CHANGELOG.md` or the docstrings changed in a way the docs check can't catch (e.g. layout, links): previewed the generated pages on a local `sc-docusaurus` (see `AGENTS.md`)
- [ ] If the change can break downstream users: listed the breaking changes and the affected repos in the description
