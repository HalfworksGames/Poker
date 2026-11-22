"""Tests for agent-token loading in the app lifespan (main.py).

Regression: agent tokens were only loaded from the *first* project in
config.json (a `break` after one loop iteration).  Agent *definitions* are
collected from every project, so when two projects diverge, agents whose
token lives in a non-first project silently ran without
``YOUTRACK_AGENT_TOKEN`` (only a warning was logged at startup).
"""

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI


def _make_project(root: Path, key: str, agents: list[dict], user_agents: list[dict]) -> str:
    """Create a temp project dir with .poker.json and .poker.user.json."""
    path = root / key
    path.mkdir()
    (path / ".poker.json").write_text(json.dumps({"agents": agents}))
    (path / ".poker.user.json").write_text(json.dumps({"agents": user_agents}))
    return str(path)


@pytest.mark.asyncio
async def test_tokens_loaded_from_all_projects(tmp_path, caplog):
    """Tokens from every project's .poker.user.json are merged — not just
    the first project's (the old `break` stopped after one project)."""
    from poker import main as main_mod

    pri = _make_project(
        tmp_path, "PRI",
        agents=[{"login": "alice", "skills": []}, {"login": "bob", "skills": []}],
        user_agents=[{"login": "alice", "token": "shared-token"}],
    )
    pkr = _make_project(
        tmp_path, "PKR",
        agents=[{"login": "alice", "skills": []}, {"login": "bob", "skills": []}],
        user_agents=[
            {"login": "alice", "token": "shared-token"},
            {"login": "bob", "token": "bob-pkr-token"},
        ],
    )

    init_acp = AsyncMock()
    sm_original = main_mod.session_manager.acp_session_manager
    main_mod.session_manager.acp_session_manager = None
    try:
        with (
            patch.object(main_mod, "get_config", return_value={"projects": {"PRI": pri, "PKR": pkr}}),
            patch.object(main_mod, "init_db", AsyncMock()),
            patch.object(main_mod, "recover_pending_queue", AsyncMock()),
            patch.object(main_mod, "init_acp", init_acp),
            caplog.at_level("WARNING", logger="poker.main"),
        ):
            async with main_mod.lifespan(FastAPI()):
                pass
    finally:
        main_mod.session_manager.acp_session_manager = sm_original

    assert init_acp.await_count == 1
    agents = init_acp.call_args.kwargs["agents"]
    # alice's token is shared (identical in both projects) — no conflict.
    assert agents["alice"][1] == "shared-token"
    # bob's token exists ONLY in PKR (the second project). The old `break`
    # never read PKR's .poker.user.json, so this is None on unfixed code.
    assert agents["bob"][1] == "bob-pkr-token"
    # Identical tokens in both projects are the normal shared case — they
    # must NOT raise a conflict warning.
    assert not [m for m in caplog.messages if "alice" in m and "conflict" in m.lower()]


@pytest.mark.asyncio
async def test_token_conflict_first_project_wins_with_warning(tmp_path, caplog):
    """When two projects define different tokens for the same agent, the
    first project in config order wins and a conflict is logged naming both
    projects — instead of silently taking whichever project happened to be
    first in the loop with the `break`."""
    from poker import main as main_mod

    pri = _make_project(
        tmp_path, "PRI",
        agents=[{"login": "alice", "skills": []}],
        user_agents=[{"login": "alice", "token": "pri-token"}],
    )
    pkr = _make_project(
        tmp_path, "PKR",
        agents=[{"login": "alice", "skills": []}],
        user_agents=[{"login": "alice", "token": "pkr-token"}],
    )

    init_acp = AsyncMock()
    sm_original = main_mod.session_manager.acp_session_manager
    main_mod.session_manager.acp_session_manager = None
    try:
        with (
            patch.object(main_mod, "get_config", return_value={"projects": {"PRI": pri, "PKR": pkr}}),
            patch.object(main_mod, "init_db", AsyncMock()),
            patch.object(main_mod, "recover_pending_queue", AsyncMock()),
            patch.object(main_mod, "init_acp", init_acp),
            caplog.at_level("WARNING", logger="poker.main"),
        ):
            async with main_mod.lifespan(FastAPI()):
                pass
    finally:
        main_mod.session_manager.acp_session_manager = sm_original

    agents = init_acp.call_args.kwargs["agents"]
    assert agents["alice"][1] == "pri-token"  # first in config order wins
    conflict_warnings = [
        m for m in caplog.messages
        if "alice" in m and "conflict" in m.lower()
    ]
    assert conflict_warnings, "expected a token-conflict warning for 'alice'"
    # The warning must name both projects so the user can find the drift.
    assert any("PRI" in m and "PKR" in m for m in conflict_warnings)


@pytest.mark.asyncio
async def test_token_conflict_across_instances_is_not_a_drift(tmp_path, caplog):
    """Conflicting tokens for the same agent across *different* YouTrack
    instances are legitimate (per-instance tokens) — no drift warning;
    first project in config order still wins."""
    from poker import main as main_mod

    pri = _make_project(
        tmp_path, "PRI",
        agents=[{"login": "alice", "skills": []}],
        user_agents=[{"login": "alice", "token": "pri-token"}],
    )
    pkr = _make_project(
        tmp_path, "PKR",
        agents=[{"login": "alice", "skills": []}],
        user_agents=[{"login": "alice", "token": "pkr-token"}],
    )
    # Point each project at a distinct YouTrack instance.
    for key, url in (("PRI", "http://yt-a:8080"), ("PKR", "http://yt-b:8080")):
        path = Path(tmp_path) / key / ".poker.user.json"
        cfg = json.loads(path.read_text())
        cfg["youtrack"] = {"base_url": url}
        path.write_text(json.dumps(cfg))

    init_acp = AsyncMock()
    sm_original = main_mod.session_manager.acp_session_manager
    main_mod.session_manager.acp_session_manager = None
    try:
        with (
            patch.object(main_mod, "get_config", return_value={"projects": {"PRI": pri, "PKR": pkr}}),
            patch.object(main_mod, "init_db", AsyncMock()),
            patch.object(main_mod, "recover_pending_queue", AsyncMock()),
            patch.object(main_mod, "init_acp", init_acp),
            caplog.at_level("WARNING", logger="poker.main"),
        ):
            async with main_mod.lifespan(FastAPI()):
                pass
    finally:
        main_mod.session_manager.acp_session_manager = sm_original

    agents = init_acp.call_args.kwargs["agents"]
    assert agents["alice"][1] == "pri-token"  # first in config order wins
    # A cross-instance conflict is the expected multi-instance case, not drift
    # — it must NOT raise the drift warning (it may be logged at info level).
    assert not [m for m in caplog.messages if "alice" in m and "conflict" in m.lower()]


@pytest.mark.asyncio
async def test_omitted_base_url_against_app_default_warns(tmp_path, caplog):
    """Mixed base_url shapes classify against the app-level default: if a
    project omits youtrack.base_url (so it runs on the default from
    config.json) and the other project states an explicit base_url that is
    exactly that default, they are on the SAME instance and a conflicting
    token must warn — not be logged as 'different YouTrack instances'."""
    from poker import main as main_mod

    APP_DEFAULT = "http://yt-default:8080"

    # PRI: no youtrack section at all -> runs on the app-level default.
    pri = _make_project(
        tmp_path, "PRI",
        agents=[{"login": "alice", "skills": []}],
        user_agents=[{"login": "alice", "token": "pri-token"}],
    )
    # PKR: explicit base_url == the app-level default, different token.
    pkr = _make_project(
        tmp_path, "PKR",
        agents=[{"login": "alice", "skills": []}],
        user_agents=[{"login": "alice", "token": "pkr-token"}],
    )
    path = Path(tmp_path) / "PKR" / ".poker.user.json"
    cfg = json.loads(path.read_text())
    cfg["youtrack"] = {"base_url": APP_DEFAULT}
    path.write_text(json.dumps(cfg))

    init_acp = AsyncMock()
    sm_original = main_mod.session_manager.acp_session_manager
    main_mod.session_manager.acp_session_manager = None
    try:
        with (
            patch.object(main_mod, "get_config", return_value={
                "projects": {"PRI": pri, "PKR": pkr},
                "youtrack": {"base_url": APP_DEFAULT},
            }),
            patch.object(main_mod, "init_db", AsyncMock()),
            patch.object(main_mod, "recover_pending_queue", AsyncMock()),
            patch.object(main_mod, "init_acp", init_acp),
            caplog.at_level("WARNING", logger="poker.main"),
        ):
            async with main_mod.lifespan(FastAPI()):
                pass
    finally:
        main_mod.session_manager.acp_session_manager = sm_original

    agents = init_acp.call_args.kwargs["agents"]
    assert agents["alice"][1] == "pri-token"  # first in config order wins
    conflict_warnings = [
        m for m in caplog.messages
        if "alice" in m and "conflict" in m.lower()
    ]
    assert conflict_warnings, (
        "same-instance conflict (omitted base_url vs app default) must warn"
    )
