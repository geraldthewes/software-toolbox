# software-toolbox

## Vendored skills

Skills from other repositories are listed in `vendor/skills.toml` and copied into `.agents/skills/` by `scripts/vendor_skills.py`. Never edit those folders by hand.

When asked to update the vendored skills:

1. Run `python3 scripts/vendor_skills.py sync`, or add a source name to update one source.
2. If it warns that a skill references one that is not vendored, read that upstream skill. Ask the user before adding it to the manifest and syncing again.
3. If it refuses because a copy was edited locally, show the user the edit. Use `--force` only once they agree to discard it.
4. Summarise the result (skills added, updated, removed; old and new commits) and show `git diff -- .agents/skills vendor`. Update the README skills table when skills are added or removed. Commit only with approval.

When asked to vendor a new skill, add it under its source in `vendor/skills.toml`, plus every skill it calls by name, then sync.

## Checks

```bash
python3 -m unittest discover -s tests -p 'test_*.py'
bash tests/install_test.sh
ruff check scripts tests && mypy --strict scripts && bandit -q -r scripts
```
