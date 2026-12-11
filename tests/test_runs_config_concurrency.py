import pytest

from romper.runs import RunError, parse_runs_table

REPOS = {"scratch": {"path": "/repos/scratch", "base_ref": "refs/heads/main"}}


def test_config_refuses_a_per_agent_limit_above_the_global_one() -> None:
    with pytest.raises(RunError, match=r"runs\.agents\.codex\.max_concurrent") as err:
        parse_runs_table(
            {
                "repos": REPOS,
                "max_concurrent": 1,
                "agents": {"codex": {"max_concurrent": 2}},
            }
        )
    assert err.value.code == "invalid_config"
    assert "runs.max_concurrent" in str(err.value)


@pytest.mark.parametrize("value", [0, 17, -1, True, 1.5, "2"])
@pytest.mark.parametrize("agent", [False, True], ids=["global", "per-agent"])
def test_config_refuses_a_zero_or_huge_limit(value, agent: bool) -> None:
    settings = {"max_concurrent": value}
    if agent:
        settings = {"agents": {"codex": settings}}
    key = "runs.agents.codex.max_concurrent" if agent else "runs.max_concurrent"
    with pytest.raises(RunError) as err:
        parse_runs_table({"repos": REPOS, **settings})
    assert err.value.code == "invalid_config"
    assert key in str(err.value)
    assert "1 to 16" in str(err.value)
