# Room access to architecture annotations

The room owner must also be a registered owner of the host or a fleet
operator. Choose a primary workspace on that host and include the explicit
`architecture` grant. The default `status` grant does not share code details.
The grant does not authorize terminal access.

Use the room workspace API with the existing host and workspace identifiers.
The following request body is an example for a new primary link.

```json
{"host":"workstation","workspace_id":"workspace-1","is_primary":true,"grants":["status","architecture"]}
```

When changing an existing grant list, preserve other intended grants and
named terminal principals. Verify the returned link reports both
`is_primary` and `host_verified`. A session in that exact workspace on that
host must report a repository matching the published snapshot. A link from
a different host with the same workspace identifier cannot supply access.

Room members can read the linked nodes. Posting annotations also requires
the room's post permission. Guests see notes only. Demoting or unlinking
the workspace, dropping the grant or revoking the host owner's proof hides
the linked annotations unless another authorized workspace still supplies
the same host and repository. Records remain stored. Refresh the room after
changing grants.
