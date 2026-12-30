-- Limit the seed to unchanged portfolio identities. Existing links and local
-- planning decisions are preserved, including the older enrollment milestone.
INSERT INTO console_milestone(tenant_id, project_id, milestone_id, title, issue_number)
SELECT p.tenant_id, p.project_id, m.milestone_id, m.title, m.issue_number
FROM console_project p
JOIN (VALUES
  ('herdr-platform', 'berlinguyinca/herdr-engineering', 'membership', 'Worker session and room membership', 1125),
  ('herdr-platform', 'berlinguyinca/herdr-engineering', 'reservations', 'Cluster capacity reservations', 1125),
  ('herdr-platform', 'berlinguyinca/herdr-engineering', 'identity', 'Per-job identity bridge', 1125),
  ('pi-engineering', 'berlinguyinca/pi-engineering', 'runner', 'Executing Slurm runner', 873),
  ('agar', 'berlinguyinca/agar', 'enrollment-delegation', 'D4 scoped enrollment delegation', 350)
) AS m(project_id, repository_id, milestone_id, title, issue_number)
ON p.project_id = m.project_id AND p.repository_id = m.repository_id
WHERE p.tenant_id = 'dev-fleet'
ON CONFLICT (tenant_id, project_id, milestone_id) DO NOTHING;
