// Hand-kept facts about every dashboard route that packages/app.js cannot say itself: the title the page prints, how to instantiate
// a parameterised route, its sub-views (tabs, filters), the selector that proves it rendered, and whether it renders from fixtures.
// scripts/gen-dashboard-sitemap.mjs merges this with what it READS from app.js (ROUTES, NAV, SECTION_TABS, the query parameters each
// view function reads) into docs/dashboard-sitemap.{json,md}; packages/dashboard-sitemap.test.js fails when app.js, this file and
// the committed sitemap drift apart. Data only (no browser imports): the generator and the unit test both load it.
//
// fixture.status: 'fixture' = the harness (visual-dashboard.mjs + dashboard-fixtures.mjs) renders it from deterministic /api/v1 fixtures
//                 'skipped' = cannot be rendered without the real server; `reason` says why. A skipped route is never counted as a pass.
// subviews[].via: how the capture reaches the sub-view: a hash (`hash`) or a step name (`step`, run by dashboard-surfaces.mjs).
// surfaces: the screens the capture matrix takes, one per slug. `hash` is relative to index.html#; `step` names a UI step.

export const ROUTE_NOTES = {
  '/overview': { title: 'Overview', proof: '#overview-dashboard', fixture: { status: 'fixture', reason: '' }, surfaces: [{ slug: 'dashboard-overview', hash: '/overview' }] },
  '/attention': { title: 'Attention', proof: '[data-attention-row]', fixture: { status: 'fixture', reason: '' }, surfaces: [{ slug: 'dashboard-attention', hash: '/attention' }] },
  '/activity': { title: 'Activity', proof: '.ac-row', fixture: { status: 'fixture', reason: '' }, surfaces: [{ slug: 'dashboard-activity', hash: '/activity' }] },
  '/herd': { title: 'Agents', proof: '.ss-row', fixture: { status: 'fixture', reason: '' }, subviews: [{ id: 'current', label: 'Current', via: { hash: '/herd' } }, { id: 'unconfirmed', label: 'Unconfirmed', via: { hash: '/herd?tab=unconfirmed' } }, { id: 'failed', label: 'Failed', via: { hash: '/herd?tab=failed' } }, { id: 'finished', label: 'Finished', via: { hash: '/herd?tab=finished' } }],
    surfaces: [{ slug: 'dashboard-agents', hash: '/herd' }] },
  '/herd/session/:id': { title: 'Agent session', proof: '.sd-title', fixture: { status: 'fixture', reason: '' }, params: { id: { example: 's-101', how: 'a session_id from GET /api/v1/sessions' } }, surfaces: [{ slug: 'dashboard-agent-session', hash: '/herd/session/s-101' }] },
  '/missions': { title: 'Missions', proof: '[data-mission-key]', fixture: { status: 'fixture', reason: '' }, subviews: [{ id: 'current', label: 'Current', via: { hash: '/missions' } }, { id: 'unconfirmed', label: 'Unconfirmed', via: { hash: '/missions?tab=unconfirmed' } }, { id: 'failed', label: 'Failed', via: { hash: '/missions?tab=failed' } }, { id: 'finished', label: 'Finished', via: { hash: '/missions?tab=finished' } }],
    surfaces: [{ slug: 'dashboard-missions', hash: '/missions', step: 'missions' }, { slug: 'dashboard-missions-finished', hash: '/missions?tab=finished' }] },
  '/missions/:id': { title: 'Mission (recorded history)', proof: '#mission-history details[data-history-panel]', fixture: { status: 'fixture', reason: '' }, params: { id: { example: 'M-301', how: 'a mission_id from GET /api/v1/missions; a pi:<id> key opens the live Pi mission instead (see the next row)' } },
    surfaces: [{ slug: 'dashboard-mission-detail', hash: '/missions/M-301' }, { slug: 'dashboard-mission-detail-pi', hash: '/missions/pi:M-201' }] },
  '/missions/:id/tests': { title: 'Mission tests and builds', proof: '#mission-tests .hd-card', fixture: { status: 'fixture', reason: '' }, params: { id: { example: 'M-301', how: 'a mission_id from GET /api/v1/missions' } }, surfaces: [{ slug: 'dashboard-mission-tests', hash: '/missions/M-301/tests' }] },
  '/missions/:id/reviews': { title: 'Mission reviews and PRs', proof: '#mission-reviews .hd-card', fixture: { status: 'fixture', reason: '' }, params: { id: { example: 'M-301', how: 'a mission_id from GET /api/v1/missions' } }, surfaces: [{ slug: 'dashboard-mission-reviews', hash: '/missions/M-301/reviews' }] },
  '/handoffs': { title: 'Handoffs', proof: '[data-handoff]', fixture: { status: 'fixture', reason: '' }, surfaces: [{ slug: 'dashboard-handoffs', hash: '/handoffs' }] },
  '/topology': { title: 'Topology', proof: '.tx-group', fixture: { status: 'fixture', reason: '' }, subviews: [{ id: 'current', label: 'Current', via: { hash: '/topology' } }, { id: 'history', label: 'History', via: { hash: '/topology?status=history' } }],
    note: 'No nav or tab entry (the lineage graph replaced it); the route still answers for old links.', surfaces: [{ slug: 'dashboard-topology', hash: '/topology' }] },
  '/collab': { title: 'Collaboration', proof: '.cx-room', fixture: { status: 'fixture', reason: '' }, surfaces: [{ slug: 'dashboard-collab', hash: '/collab' }] },
  '/teams': { title: 'Your teams', proof: '#teams li', fixture: { status: 'fixture', reason: '' }, surfaces: [{ slug: 'dashboard-teams', hash: '/teams' }] },
  '/team-map': { title: 'Team map', proof: '[data-tm-canvas]', fixture: { status: 'fixture', reason: '' }, query: { root: 'a work-graph root node id' }, surfaces: [{ slug: 'dashboard-team-map', hash: '/team-map?root=project:atlas' }] },
  '/hosts': { title: 'Hosts', fixture: { status: 'fixture', reason: '' }, proof: '[data-host-card]', subviews: [{ id: 'all', label: 'All hosts', via: { hash: '/hosts' } }, { id: 'drift', label: 'Drifted only', via: { hash: '/hosts?drift=1' } }],
    surfaces: [{ slug: 'dashboard-hosts', hash: '/hosts' }, { slug: 'dashboard-hosts-drift', hash: '/hosts?drift=1' }] },
  '/hosts/:id': { title: 'Host', fixture: { status: 'fixture', reason: '' }, proof: '[data-section="gauges"]', params: { id: { example: 'beast', how: 'a host_id from GET /api/v1/hosts' } }, subviews: [{ id: '1h', label: '1 hour', via: { hash: '/hosts/beast' } }, { id: '24h', label: '24 hours', via: { hash: '/hosts/beast?range=24h' } }],
    surfaces: [{ slug: 'dashboard-host-detail', hash: '/hosts/beast' }] },
  '/ai-sync': { title: 'AI sync', fixture: { status: 'fixture', reason: '' }, proof: '.ais-table', surfaces: [{ slug: 'dashboard-ai-sync', hash: '/ai-sync' }] },
  '/services': { title: 'Services (catalog)', fixture: { status: 'fixture', reason: '' }, proof: '.sc-row', subviews: [{ id: 'current', label: 'Current', via: { hash: '/services' } }, { id: 'all', label: 'All records', via: { hash: '/services?all=1' } }], surfaces: [{ slug: 'dashboard-services', hash: '/services' }] },
  '/services/:id': { title: 'Service', fixture: { status: 'fixture', reason: '' }, proof: '[data-service-state]', params: { id: { example: 'svc-1', how: 'a service_id from GET /api/v1/services' } }, surfaces: [{ slug: 'dashboard-service-detail', hash: '/services/svc-1' }] },
  '/fabric-services': { title: 'Services (fabric)', fixture: { status: 'fixture', reason: '' }, proof: 'table.fabric-services', surfaces: [{ slug: 'dashboard-fabric-services', hash: '/fabric-services' }] },
  '/local-services': { title: 'Services (local)', fixture: { status: 'fixture', reason: '' }, proof: '.sc-row', surfaces: [{ slug: 'dashboard-local-services', hash: '/local-services' }] },
  '/system-services': { title: 'Services (system)', fixture: { status: 'fixture', reason: '' }, proof: '.sc-row', surfaces: [{ slug: 'dashboard-system-services', hash: '/system-services' }] },
  '/agent-ops': { title: 'Agent Operations', proof: '#agent-ops', fixture: { status: 'pending', reason: '' }, surfaces: [{ slug: 'dashboard-agent-ops', hash: '/agent-ops' }] },
  '/build-cache': { title: 'Build cache', proof: '#build-cache', fixture: { status: 'pending', reason: '' }, surfaces: [{ slug: 'dashboard-build-cache', hash: '/build-cache' }] },
  '/build-cache/:id': { title: 'Build', proof: '#build-cache', fixture: { status: 'pending', reason: '' }, params: { id: { example: 'b-1', how: 'a build id from the build cache list' } }, surfaces: [{ slug: 'dashboard-build-detail', hash: '/build-cache/b-1' }] },
  '/library': { title: 'Library', proof: '#artifact-library', fixture: { status: 'pending', reason: '' }, surfaces: [{ slug: 'dashboard-library', hash: '/library' }] },
  '/library/:id': { title: 'Library item', proof: '#library-item', fixture: { status: 'pending', reason: '' }, params: { id: { example: 'item-1', how: 'an item id from the library list' } }, surfaces: [{ slug: 'dashboard-library-item', hash: '/library/item-1' }] },
  '/settings': { title: 'Settings', proof: '#settings', fixture: { status: 'pending', reason: '' }, surfaces: [{ slug: 'dashboard-settings', hash: '/settings' }] },
  '/diagnostics': { title: 'Diagnostics', proof: '[data-tl-session]', fixture: { status: 'fixture', reason: '' }, surfaces: [{ slug: 'dashboard-diagnostics', hash: '/diagnostics' }] },
  '/llm': { title: 'Usage (LLM)', fixture: { status: 'fixture', reason: '' }, proof: '.llm-tiles', query: { window: '1h|6h|24h|7d|30d', project: 'filter', model: 'filter', mission: 'filter' }, surfaces: [{ slug: 'dashboard-llm', hash: '/llm' }] },
  '/llm/session/:id': { title: 'Usage: one session', fixture: { status: 'fixture', reason: '' }, proof: '.llm-tiles', params: { id: { example: 's-101', how: 'a session_id from GET /api/v1/sessions' } }, surfaces: [{ slug: 'dashboard-llm-session', hash: '/llm/session/s-101' }] },
  '/analytics': { title: 'Analytics', fixture: { status: 'fixture', reason: '' }, proof: '[data-analytics-panel]', surfaces: [{ slug: 'dashboard-analytics', hash: '/analytics' }] },
  '/analytics/missions': { title: 'Analytics: missions', fixture: { status: 'fixture', reason: '' }, proof: '[data-analytics-panel]', surfaces: [{ slug: 'dashboard-analytics-missions', hash: '/analytics/missions' }] },
  '/analytics/models': { title: 'Analytics: models', fixture: { status: 'fixture', reason: '' }, proof: '.hd-card', surfaces: [{ slug: 'dashboard-analytics-models', hash: '/analytics/models' }] },
  '/analytics/hosts': { title: 'Analytics: hosts', fixture: { status: 'fixture', reason: '' }, proof: 'herdr-metric', surfaces: [{ slug: 'dashboard-analytics-hosts', hash: '/analytics/hosts' }] },
  '/analytics/tokens': { title: 'Analytics: tokens', fixture: { status: 'fixture', reason: '' }, proof: 'table.hd-table', surfaces: [{ slug: 'dashboard-analytics-tokens', hash: '/analytics/tokens' }] },
  '/analytics/stages': { title: 'Analytics: stages', fixture: { status: 'fixture', reason: '' }, proof: 'table.hd-table', surfaces: [{ slug: 'dashboard-analytics-stages', hash: '/analytics/stages' }] },
  '/analytics/usage': { title: 'Analytics: usage', fixture: { status: 'fixture', reason: '' }, proof: 'table.hd-table', surfaces: [{ slug: 'dashboard-analytics-usage', hash: '/analytics/usage' }] },
  '/ci': { title: 'CI', proof: '[data-ci-workspace]', fixture: { status: 'fixture', reason: '' }, query: { tab: 'current|unconfirmed|failed|finished', search: 'text', workspace: 'filter', repository: 'filter', provider: 'filter', mission: 'filter', session: 'filter' }, surfaces: [{ slug: 'dashboard-ci', hash: '/ci' }] },
  '/deployments': { title: 'Deployments', proof: '#deployments tbody tr', fixture: { status: 'fixture', reason: '' }, surfaces: [{ slug: 'dashboard-deployments', hash: '/deployments' }] },
  '/reviews': { title: 'Plan reviews', proof: '#view [data-rv-item]', fixture: { status: 'fixture', reason: '' }, surfaces: [{ slug: 'dashboard-reviews', hash: '/reviews' }] },
  '/review-gate': { title: 'Review gate', proof: '.rg-panel', fixture: { status: 'fixture', reason: '' }, surfaces: [{ slug: 'dashboard-review-gate', hash: '/review-gate' }] },
  '/github': { title: 'Issues', proof: '[data-gh-issue]', fixture: { status: 'fixture', reason: '' }, surfaces: [{ slug: 'dashboard-github', hash: '/github' }] },
  '/github/projects': { title: 'Boards', proof: '.ghp-column', fixture: { status: 'fixture', reason: '' }, subviews: [{ id: 'board', label: 'Board layout', via: { hash: '/github/projects' } }, { id: 'list', label: 'Flat list layout', via: { hash: '/github/projects?layout=list' } }],
    surfaces: [{ slug: 'dashboard-github-projects', hash: '/github/projects' }] },
  '/artifacts': { title: 'Artifacts', proof: '#artifact-registry tbody tr', fixture: { status: 'fixture', reason: '' }, surfaces: [{ slug: 'dashboard-artifacts', hash: '/artifacts' }] },
  '/artifacts/:id': { title: 'Artifact', proof: '#artifact-detail', fixture: { status: 'fixture', reason: '' }, params: { id: { example: 'art-1', how: 'an artifact_id from GET /api/v1/artifacts' } }, query: { version: 'a version id' }, surfaces: [{ slug: 'dashboard-artifact-detail', hash: '/artifacts/art-1' }] },
  '/publications': { title: 'Publications', proof: '#publication-registry tbody tr', fixture: { status: 'fixture', reason: '' }, surfaces: [{ slug: 'dashboard-publications', hash: '/publications' }] },
  '/memory': { title: 'Memory', proof: '.mem-row', fixture: { status: 'fixture', reason: '' }, surfaces: [{ slug: 'dashboard-memory', hash: '/memory?q=gateway' }, { slug: 'dashboard-memory-detail', hash: '/memory?q=gateway', step: 'memory-open' }] },
};
