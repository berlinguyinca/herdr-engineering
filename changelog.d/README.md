# Changelog fragments

Do not edit the `## [Unreleased]` section of `CHANGELOG.md` in a pull request. Add one new file here instead,
named after your branch with `/` replaced by `-` (for example `feat-secret-store.md`):

```markdown
### Add: one line saying what changed

- Why: the problem or evidence.
- What users and agents see now.
```

Every pull request used to add lines at the top of `## [Unreleased]`, so whichever merged first left the others in
conflict on GitHub's merge (which CI uses), and each needed another full CI run. A new file never conflicts.

- `python3 scripts/changelog.py check`: every fragment starts with a `### ` heading (CI runs it in the unit tests).
- `python3 scripts/changelog.py render`: the changelog as it will read, fragments included.
- `python3 scripts/changelog.py collect`: at release time, fold the fragments into `CHANGELOG.md` and delete them.
