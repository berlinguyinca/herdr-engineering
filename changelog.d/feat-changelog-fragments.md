### Change: changelog entries are fragment files under changelog.d/

- Why: on 2026-12-11 every open herdr-engineering PR (#1078, #1082, #1083, #1098) added lines at the top of `## [Unreleased]`. Each merge left the others unmergeable on GitHub, which CI also uses to merge (`merge=union` only helps local merges), and each conflict cost another full CI run of an hour or more.
- A pull request adds `changelog.d/<branch-with-dashes>.md` instead of editing CHANGELOG.md. `scripts/changelog.py check|render|collect` validates, previews and (at release) folds the fragments into CHANGELOG.md. AGENTS.md and docs/ci-and-reviews.md say so.
