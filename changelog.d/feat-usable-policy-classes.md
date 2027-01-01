### Added: policy classes that can be used

- A proposal made with approve as class now asks for a 7 day window instead of 5 minutes, and a ceiling of at least 1.00 in its currency, so a free action can become a class. It stays inactive until the owner approves it.
- `POST /api/v1/policy-classes/{name}/renew` proposes an approved class again with the same terms under a new name. It activates nothing. `GET /api/v1/watchers/weekly` lists the classes to renew in `renewals`.
- Any operator can suspend a class. Approve, resume, widen and revoke still need the configured `policy_class_owner`.
- A class proposed through the API puts one `policy_class_proposal` item in the decision inbox.
