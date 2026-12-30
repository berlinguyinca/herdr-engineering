# 0100 — Pi Engineering and AutoSpec Semantic Integration

## Goal

Make HerdR Engineering understand the engineering workflow semantically without taking control of it.

## Ownership

Pi Engineering manages workers, dependencies, policy, reviews and repairs. AutoSpec owns the specification and issue workflow. HerdR Engineering consumes typed lifecycle/state and offers navigation/actions back through documented interfaces.

## Pi Engineering integration requirements

Honor the staged Herdr runtime migration design already specified in Pi Engineering:

- Herdr is an external runtime dependency;
- Pi Engineering accesses runtime concerns behind its `AgentRuntime` abstraction;
- normalized worker states/events and structured `WorkerResult` are emitted;
- worktree ownership is explicit;
- artifact-first bounded communication prevents oversized 413-style request bodies;
- dynamic model/context metadata comes from Tern/provider capabilities rather than fixed context constants;
- legacy runtime stays available until parity/recovery/canary/rollback gates pass.

HerdR Engineering should consume these semantic events and expose deep links to the owning Pi session/worktree/artifacts.

## AutoSpec correlation

Correlate spec → issue → worker/session → worktree → commit/PR/test/CI/review through stable identifiers. Leave ownership unknown when the integration provides no explicit issue identifier.

## Cross-repository changes

If Pi Engineering/AutoSpec lacks a needed event/endpoint, add the smallest compatible contract in that owning repository and pin the required version. Do not reproduce their orchestration logic inside HerdR Engineering.

## Exit gate

Verify an AutoSpec issue with several Pi workers. Each worker must link to its native session and worktree. Confirm that the issue status comes from its owner and recovery creates no duplicate workers. HerdR displays migration and canary state. Pi Engineering controls the rollout.
