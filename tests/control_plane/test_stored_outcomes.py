"""Read-only summaries of retained terminal outcomes."""
from herdr_engineering.control_plane.attention_inbox import AttentionInbox
from herdr_engineering.control_plane.mission_outcome import MissionOutcomes, missions_config
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_mission_outcome import HOUR, NOW, _full_mission


def _world(**cfg):
    clock = [NOW]
    repo = ControlPlaneRepo(now=lambda: clock[0])
    config = missions_config({"outcomes": cfg} if cfg else None)
    outcomes = MissionOutcomes(repo, config, now=lambda: clock[0])
    repo.mission_outcomes = outcomes
    inbox = AttentionInbox(repo, ci_snapshot=lambda: {"status": "ok", "pipelines": {}}, now=lambda: clock[0])
    return repo, clock, outcomes, inbox, config


def test_outcome_summaries_feed_the_catalog_rows():
    from herdr_engineering.control_plane.mission_outcome import outcome_summaries
    world = _world(stale_close_hours=1)
    repo, clock = world[0], world[1]
    _full_mission(repo)
    clock[0] += HOUR
    repo.set_mission_stage("m1", "complete")
    repo.upsert_mission("bad", title="bad", stage="implementation")
    repo.set_mission_stage("bad", "failed")
    repo.upsert_mission("quiet", title="quiet", stage="implementation")
    repo.upsert_mission("running", title="running", stage="implementation")
    clock[0] += 3 * HOUR
    repo.mission_outcomes.sweep(force=True)
    out = outcome_summaries(repo)
    assert out["m1"] == {"result": "succeeded", "final_stage": "complete", "inferred": False, "ended_at": out["m1"]["ended_at"],
                         "duration_s": HOUR, "agent_count": 2, "repository": "org/app", "last_event": "PR #214 merged",
                      "prs": [{"repository": "org/app", "number": 214}]}
    assert out["bad"]["result"] == "failed" and out["bad"]["last_event"] == "Ended: failed"
    assert out["quiet"]["result"] == "unknown" and out["quiet"]["inferred"] is True
    repo.set_mission_stage("m1", "implementation")                 # reopened: its old outcome no longer describes it
    assert "m1" not in outcome_summaries(repo)
