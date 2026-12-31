### Fixed: complete the links of related records

A pull request now lists the agents of its own CI runs. A run ID that two CI providers share answers with "ci" in `partial` instead of 404, and only records that such runs would have linked to report CI as partial. The related records of a session no longer include runs created outside its time; the CI page still links runs by repository and commit alone. Retained runs are normalized once until a CI record changes instead of on every request. A CI run with an empty forge host keeps its session links.
