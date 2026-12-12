---
name: verify-deploy
description: Deploy a service the way the existing infrastructure does it and prove the deployment from outside - right host, the reference service's own deploy path, DNS via Route53, TLS, HTTP->HTTPS, health, every route, the deployed commit, MCP handshake, no stubs in the deployed tree, and the golden functional fixture against the public URL. Use whenever asked to deploy, release, publish, roll out, "put it on whiteale/hive/kvm", configure DNS or SSL, or before saying anything is "deployed", "live" or "public". Triggers on "deploy", "release", "go live", "DNS", "SSL", "certificate", "Route53", "nginx", "systemd", "production".
---

# Deploy through the existing path, then prove it from outside

## Before deploying

1. **Find how the reference or sibling service is deployed, and copy that path.** Read its
   `ops/deploy`, ansible role, CI deploy step, systemd unit, nginx conf and DNS record
   (`aws route53 list-resource-record-sets --hosted-zone-id <zone> | grep <sibling>`).
   Deploy to the same host class by the same mechanism. Do not invent a parallel one
   (new Cognito pool, new nginx layout, new deploy script) unless the owner asked.
2. **Confirm the host** is the one the sibling service runs on, with evidence (`ssh <host>
   systemctl status <sibling>`). Never deploy onto a CI runner or build host because ssh happened to work.
3. **Ship from a merged PR**, not a work branch. Go branch, PR, CI green, merge, then deploy
   that commit. Never `sed`/`nano`/`git stash` on the production box. Every change goes through the repo.
4. **Runtime mismatch** (e.g. host has Python 3.9, code needs 3.10+): bring the right
   runtime (`uv python install`, a container on a container host, the sibling's runtime). Never strip a
   dependency (e.g. removing MCP from requirements) or write a stub module to make the
   service start. Find the real runtime first: the sibling's runtime, `uv python install`,
   a container on a container host. Only if none of those works is it the owner's call:
   report NOT DONE with what you tried and keep the old version serving.
5. **DNS and TLS are part of the deployment**, not a follow-up. The lab manages DNS in
   Route53 (`aws route53 change-resource-record-sets`) and certificates with certbot on the
   serving host. Use them. Write change files under the repo's gitignored `.deploy/`, not `/tmp`.

## After deploying: prove it from outside

```bash
SK=$(ls -d ~/.claude/skills/verify-deploy ~/.codex/skills/verify-deploy ~/.pi/agent/skills/verify-deploy ~/.config/opencode/skills/verify-deploy 2>/dev/null | head -1)
MCP_URL=https://svc.mcp.metabolomics.us/mcp bash "$SK/scripts/probe.sh" https://svc.metabolomics.us "$(git rev-parse HEAD)" /docs /v1/capabilities
ssh <host> 'bash -s --' < "$SK/../verify-functional/scripts/stub_scan.sh" /opt/<svc>/app   # the deployed tree
python3 "$SK/../verify-web/scripts/crawl.py" https://svc.metabolomics.us/ .verify/web --reference https://<reference>/
# + for a web UI: the Screenwright capture from verify-web (`sw test` with base_url = the public URL), screenshots opened
# + the golden known-answer fixtures from verify-functional, against the public URL
```

The service should expose its git commit in `/healthz` or `/version`, so you can prove which code is
live. Add that if it is missing.

Open the bare hostname (`https://<host>/`) in a browser too, for API and MCP hosts as well.
A 200 is not enough: one MCP rollout passed every `/mcp` check while its hostname served
nginx's default "HTTP Server Test Page". `probe.sh` now fails on default server pages; the
fix is a `location /` in the vhost that serves the service's docs or landing page at `/` itself. The
probe's route check fails any redirect to a different path, so a root redirect to `/docs` shows up as
`FAIL route /: redirected to ...`. If you want that redirect, keep it and report that one probe line
as an intentional, owner-approved deviation, with `/docs` probed as its own route.

A deployment is complete only when all of these pass. Report each result separately: DNS, TLS,
redirect, routes, commit, MCP, stub scan, crawl, golden fixtures. "Service is up" and
"healthz returns ok" are not a deployment report.

## Rollback note

State how to roll back (previous commit or unit, the DNS change id) in the final report.
