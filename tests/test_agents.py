"""Scripts on this computer calling the API with the agent key."""

import os
import stat

import server
from jobby.agents import agent_key_path, ensure_agent_key


def _agent(api, method, path, payload=None, name="fit-checker", key=None):
    """A script-shaped request: no Origin, no session token, the agent key."""
    if key is None:
        key = ensure_agent_key(server.Handler.db_path)
    headers = {"Authorization": "Bearer " + key}
    if name is not None:
        headers["X-Jobby-Agent"] = name
    return api.request(method, path, payload, headers=headers, origin="", token="")


def test_a_script_without_the_key_is_refused(api):
    # No Origin and no session token: the dashboard's guard turns it away.
    refused = api.request("POST", "/api/applications", {"company": "A", "role": "B"}, origin="", token="")
    assert refused.status == 403
    wrong = _agent(api, "POST", "/api/applications", {"company": "A", "role": "B"}, key="nope")
    assert wrong.status == 401
    assert api.get("/api/applications").data == []


def test_the_key_is_kept_beside_the_database_for_this_user_only(api):
    key = ensure_agent_key(server.Handler.db_path)
    path = agent_key_path(server.Handler.db_path)
    assert os.path.dirname(path) == os.path.dirname(os.path.abspath(server.Handler.db_path))
    assert ensure_agent_key(server.Handler.db_path) == key  # stable once made
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_an_agent_works_under_v1_and_leaves_a_trail(api):
    created = _agent(
        api,
        "POST",
        "/api/v1/applications",
        {"company": "Siemens", "role": "Engineer", "phase": "to_apply"},
        name="job-scout",
    )
    assert created.status == 201
    path = "/api/v1/applications/%d" % created.data["id"]

    updated = _agent(api, "PATCH", path, {"match_pct": 81, "fit_gaps": "German C1", "role": "Engineer"})
    assert updated.status == 200
    # A PATCH that changes nothing leaves no line behind.
    assert _agent(api, "PATCH", path, {"match_pct": 81}).status == 200

    attached = _agent(
        api,
        "POST",
        path + "/documents",
        {"kind": "cover_letter", "filename": "draft.txt", "content_type": "text/plain", "data": "aGk="},
        name="writer",
    )
    assert attached.status == 201

    detail = api.get("/api/applications/%d" % created.data["id"]).data
    assert [(a["actor"], a["action"], a["detail"]) for a in detail["activity"]] == [
        ("job-scout", "saved it to apply", ""),
        ("fit-checker", "updated", "match, fit"),
        ("writer", "attached", "draft.txt"),
    ]

    # The dashboard's own edits are the user's, and are not logged as an agent's.
    api.patch("/api/applications/%d" % created.data["id"], {"notes": "mine"})
    assert len(api.get("/api/applications/%d" % created.data["id"]).data["activity"]) == 3


def test_an_agent_name_is_cleaned_and_defaults(api):
    made = _agent(api, "POST", "/api/applications", {"company": "A", "role": "B"}, name="<b>evil</b>")
    assert made.status == 201
    nameless = _agent(api, "POST", "/api/applications", {"company": "C", "role": "D"}, name=None)
    actors = [
        api.get("/api/applications/%d" % job["id"]).data["activity"][0]["actor"]
        for job in (made.data, nameless.data)
    ]
    assert actors == ["bevilb", "agent"]


def test_an_agent_import_is_logged_on_each_job(api):
    result = _agent(
        api,
        "POST",
        "/api/v1/import",
        {"applications": [{"company": "A", "role": "One"}, {"company": "B", "role": "Two"}]},
        name="job-scout",
    )
    assert result.data["imported"] == 2
    for job in api.get("/api/applications").data:
        activity = api.get("/api/applications/%d" % job["id"]).data["activity"]
        assert [(a["actor"], a["action"]) for a in activity] == [("job-scout", "imported it")]


def test_the_key_opens_a_locked_profile(api):
    profile = api.post("/api/profiles", {"name": "Locked"}).data
    headers = {"X-Profile-Id": str(profile["id"])}
    assert api.post("/api/profiles/%d/pin" % profile["id"], {"pin": "4321"}, headers=headers).status == 200
    assert api.get("/api/applications", headers=headers).status == 423
    key = ensure_agent_key(server.Handler.db_path)
    listed = api.request(
        "GET",
        "/api/applications",
        headers=dict(headers, Authorization="Bearer " + key),
        origin="",
        token="",
    )
    assert listed.status == 200
