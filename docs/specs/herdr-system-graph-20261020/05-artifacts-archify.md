# Artifact Studio + Archify

> Historical notes edited to remove retired interfaces. See the [original revision](https://github.com/berlinguyinca/herdr-engineering/blob/dda87b91cb4c81e9b415e57be9f680fe15edf79e/docs/specs/herdr-system-graph-20261020/05-artifacts-archify.md) for the complete record.

Adapter contract: input = graph snapshot + diagram intent + scope + filters + provenance; output = typed validated diagram specification, deterministic layout metadata, HTML/SVG/PNG when supported, manifest, version and source references. Pin upstream revision, license notices and dependencies; sandbox generated HTML, enforce CSP, sanitize links, and block untrusted scripts.

Diagram families: architecture, dependency, sequence, dataflow, class, ERD, timeline, waterfall. Confirm actual upstream support before promising each format. Preserve editable source spec and reproducible rendering; artifact versions link to graph snapshot IDs.

CLI and Pi slash commands only for authoring: `/artifact architecture`, `/artifact repo-map`, `/artifact request-flow`, `/artifact impact`. Web viewer is read-only with permitted comments/annotations/sharing, including restricted authenticated guests and optionally public read-only links under policy.

Do not render entire graph as static HTML on every event. Live canvas consumes graph diffs; Archify creates on-demand or scheduled durable snapshots for reviews, PRs, reports and sharing.
