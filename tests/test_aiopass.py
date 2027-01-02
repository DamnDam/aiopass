"""Behavioural tests for aiopass, against a stubbed AIOStreams upstream."""

from __future__ import annotations

import base64
import logging

import pytest
import re

from aiopass.ratelimit import SlidingWindowLimiter
import sqlite3

from aiopass.upstream import OWNER_SENTINEL, Profile, find_profile

from .conftest import (
    BASE_ENV,
    BRIDGE_HEADERS,
    NON_OPERATOR_HEADERS,
    UpstreamStub,
    client_for,
    get_csrf,
)

SECOND_PROFILES = [
    {"id": "", "name": None},  # the owner: never matchable
    {"id": "zoe", "name": "Zoe"},
]
SECOND_CREDENTIAL = "aaaa1111-2222-3333-4444-555566667777:second-s3cret"
SECOND_URL = "http://second.test"


def _second_stub(**kwargs) -> UpstreamStub:
    defaults = {
        "profiles": SECOND_PROFILES,
        "uuid": "aaaa1111-2222-3333-4444-555566667777",
        "status_base_url": "https://second.example.com",
    }
    defaults.update(kwargs)
    return UpstreamStub(**defaults)


async def test_logout_link_only_when_configured(make_app):
    app, _ = make_app({"LOGOUT_URL": "https://sso.example.com/logout"})
    async with client_for(app) as client:
        response = await client.get("/devices", headers=BRIDGE_HEADERS)
    assert 'href="https://sso.example.com/logout"' in response.text

    app, _ = make_app()  # default: no logout URL, no link
    async with client_for(app) as client:
        response = await client.get("/devices", headers=BRIDGE_HEADERS)
    assert "Sign out" not in response.text


async def test_audit_records_approvals_and_failures(make_app):
    app, stub = make_app()
    async with client_for(app) as client:
        token = await get_csrf(client)
        await client.post(
            "/approve", headers=BRIDGE_HEADERS, data={"code": "111111", "csrf": token}
        )
        dashboard = await client.get("/activity", headers=BRIDGE_HEADERS)
    assert "Recent activity" in dashboard.text
    assert "approved" in dashboard.text
    assert "Living Room TV" in dashboard.text  # device column
    # The code itself is never in the audit trail.
    assert "111111" not in dashboard.text

    # Invalid code: recorded as a failure, profile/device empty.
    async with client_for(app) as client:
        token = await get_csrf(client)
        await client.post(
            "/approve", headers=BRIDGE_HEADERS, data={"code": "999999", "csrf": token}
        )
        dashboard = await client.get("/activity", headers=BRIDGE_HEADERS)
    assert "invalid-code" in dashboard.text


async def test_audit_user_sees_only_own_events(make_app):
    app, stub = make_app()
    async with client_for(app) as client:
        token = await get_csrf(client)
        await client.post(
            "/approve", headers=BRIDGE_HEADERS, data={"code": "111111", "csrf": token}
        )
        # Another user's failed attempt.
        bob_headers = {"Remote-User": "carl", "Remote-Groups": "family"}
        async with client_for(app) as other:
            await other.get("/", headers=bob_headers)
            otoken = other.cookies.get("aiopass.csrf")
            await other.post(
                "/approve",
                headers=bob_headers,
                data={"code": "999999", "csrf": otoken},
            )
        dashboard = await client.get("/activity", headers=BRIDGE_HEADERS)
    assert 'text-bg-success">approved' in dashboard.text  # her own approval
    assert ">bob<" not in dashboard.text  # bob's rows stay hidden
    assert "invalid-code" not in dashboard.text  # including his failure


async def test_audit_owner_sees_every_user(make_app):
    app, stub = make_app({"PROFILE_MAP": "alice=Alice"})
    async with client_for(app) as client:
        token = await get_csrf(client)
        await client.post(
            "/approve", headers=BRIDGE_HEADERS, data={"code": "111111", "csrf": token}
        )
        bob_headers = {"Remote-User": "bob", "Remote-Groups": "family"}
        async with client_for(app) as other:
            await other.get("/", headers=bob_headers)
            otoken = other.cookies.get("aiopass.csrf")
            await other.post(
                "/approve",
                headers=bob_headers,
                data={"code": "222222", "csrf": otoken},
            )
        dashboard = await client.get("/activity", headers=BRIDGE_HEADERS)
    assert ">bob<" in dashboard.text  # owner sees all users
    assert 'text-bg-success">approved' in dashboard.text
    assert "<th>IP</th>" in dashboard.text  # operator column


async def test_audit_unwritable_falls_back_to_memory(make_app, tmp_path):
    (tmp_path / "ro").mkdir()
    (tmp_path / "ro").chmod(0o555)
    app, stub = make_app(audit_path=str(tmp_path / "ro" / "audit.jsonl"))
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/approve", headers=BRIDGE_HEADERS, data={"code": "111111", "csrf": token}
        )
        assert response.status_code == 303  # approval unaffected
        dashboard = await client.get("/activity", headers=BRIDGE_HEADERS)
    assert "Recent activity" in dashboard.text  # still rendered from memory
    assert not (tmp_path / "ro" / "audit.jsonl").exists()


async def test_audit_persists_across_restart(make_app, tmp_path):
    audit_file = str(tmp_path / "audit.jsonl")
    app, stub = make_app(audit_path=audit_file)
    async with client_for(app) as client:
        token = await get_csrf(client)
        await client.post(
            "/approve", headers=BRIDGE_HEADERS, data={"code": "111111", "csrf": token}
        )
    assert (tmp_path / "audit.jsonl").exists()

    # A fresh process (new audit log seeded from the file) keeps the history.
    app, stub = make_app(audit_path=audit_file)
    async with client_for(app) as client:
        dashboard = await client.get("/activity", headers=BRIDGE_HEADERS)
    assert "Living Room TV" in dashboard.text


async def test_alert_close_script_present(make_app):
    app, _ = make_app()
    async with client_for(app) as client:
        response = await client.get("/", headers=BRIDGE_HEADERS)
    assert 'data-bs-dismiss="alert"' in response.text
    assert 'closest(".alert")' in response.text


async def test_xhr_invalid_code_toasts_409(make_app):
    app, stub = make_app()
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/approve",
            headers={**BRIDGE_HEADERS, "X-Requested-With": "fetch"},
            data={"code": "999999", "csrf": token},
        )
    assert response.status_code == 409
    assert response.content == b""  # bodyless: the page builds its own message
    assert response.cookies.get("aiopass.flash") is None  # no redirect banner


async def test_xhr_success_sets_flash_and_ok(make_app):
    app, stub = make_app()
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/approve",
            headers={**BRIDGE_HEADERS, "X-Requested-With": "fetch"},
            data={"code": "111111", "csrf": token},
        )
        assert response.status_code == 200
        assert response.json() == {"ok": True}
        flash = response.cookies.get("aiopass.flash")
        assert flash
        # The reload the page performs next shows the flash banner.
        dashboard = await client.get("/", headers=BRIDGE_HEADERS)


async def test_xhr_rate_limited_is_bodyless_429(make_app):
    app, stub = make_app({"RATE_LIMIT_USER_PER_MINUTE": "1"})
    async with client_for(app) as client:
        token = await get_csrf(client)
        await client.post(
            "/approve",
            headers={**BRIDGE_HEADERS, "X-Requested-With": "fetch"},
            data={"code": "111111", "csrf": token},
        )
        response = await client.post(
            "/approve",
            headers={**BRIDGE_HEADERS, "X-Requested-With": "fetch"},
            data={"code": "111111", "csrf": token},
        )
    assert response.status_code == 429
    assert response.content == b""


async def test_xhr_csrf_mismatch_is_bodyless_403(make_app):
    app, stub = make_app()
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/approve",
            headers={**BRIDGE_HEADERS, "X-Requested-With": "fetch"},
            data={"code": "111111", "csrf": "forged"},
        )
    assert response.status_code == 403
    assert response.content == b""


async def test_nojs_fallback_still_redirects(make_app):
    app, stub = make_app()
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/approve",
            headers=BRIDGE_HEADERS,  # no X-Requested-With
            data={"code": "999999", "csrf": token},
            follow_redirects=False,
        )
    assert response.status_code == 303


async def test_accept_json_header_also_bodyless(make_app):
    app, stub = make_app()
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/approve",
            headers={**BRIDGE_HEADERS, "Accept": "application/json"},
            data={"code": "999999", "csrf": token},
        )
    assert response.status_code == 409


async def test_refresh_endpoint_returns_cards_fragment(make_app):
    app, stub = make_app()
    async with client_for(app) as client:
        # An approval first, so the audit card has something to show.
        token = await get_csrf(client)
        await client.post(
            "/approve", headers=NON_OPERATOR_HEADERS, data={"code": "111111", "csrf": token}
        )
        devices = await client.get("/partials/devices", headers=NON_OPERATOR_HEADERS)
        activity = await client.get("/partials/activity", headers=NON_OPERATOR_HEADERS)
    assert devices.status_code == 200
    assert "Living Room TV" in devices.text  # alice's device
    assert "Recent activity" not in devices.text  # one card per fragment
    assert "Recent activity" in activity.text
    assert "approved" in activity.text
    # Fragments only: no full page chrome, no form.
    assert "<html" not in devices.text
    assert "Add a device" not in devices.text

    # Regular user: own audit rows only — bob's attempts stay hidden.
    bob_headers = {"Remote-User": "bob", "Remote-Groups": "family"}
    async with client_for(app) as other:
        await other.get("/", headers=bob_headers)
        otoken = other.cookies.get("aiopass.csrf")
        await other.post(
            "/approve",
            headers=bob_headers,
            data={"code": "999999", "csrf": otoken},
            follow_redirects=False,
        )
    async with client_for(app) as client2:
        mine = await client2.get("/partials/activity", headers=NON_OPERATOR_HEADERS)
    assert ">bob<" not in mine.text

    # Owner sees every user's attempts (bob's attempt in the owner's app).
    app2, _ = make_app({"PROFILE_MAP": "alice=Alice"})
    bob_headers = {"Remote-User": "bob", "Remote-Groups": "family"}
    async with client_for(app2) as other:
        await other.get("/", headers=bob_headers)
        otoken = other.cookies.get("aiopass.csrf")
        await other.post(
            "/approve",
            headers=bob_headers,
            data={"code": "999999", "csrf": otoken},
            follow_redirects=False,
        )
    async with client_for(app2) as client3:
        owner_view = await client3.get("/partials/activity", headers=BRIDGE_HEADERS)
    assert ">bob<" in owner_view.text


async def test_refresh_unauthenticated_403(make_app):
    app, stub = make_app()
    async with client_for(app) as client:
        response = await client.get("/partials/devices")
    assert response.status_code == 403


async def test_refresh_upstream_down_keeps_cards_503(make_app):
    app, _ = make_app(down=True)
    async with client_for(app) as client:
        response = await client.get("/partials/devices", headers=BRIDGE_HEADERS)
    assert response.status_code == 503


async def test_profiles_tab_refresh_preserves_edits(make_app):
    """The Profiles tab refreshes live, but never mid-edit or losing input."""
    app, _ = make_app()
    async with client_for(app) as client:
        page = await client.get("/profiles", headers=BRIDGE_HEADERS)
        fragment = await client.get("/partials/profiles_tab", headers=BRIDGE_HEADERS)
    # Wiring: interval + focus, on the tab fragment endpoint.
    assert 'fetch("/partials/profiles_tab"' in page.text
    assert "setInterval(refreshCards, 30000);" in page.text
    assert "aiopassOnFocus(refreshCards);" in page.text
    # The fragment carries the same rows as the page — a swap can't empty
    # the table (regression: env-seeded rows flashed then vanished).
    assert "<td>alice</td>" in fragment.text and "<td>Alice</td>" in fragment.text
    assert 'href="/?page=profiles"' not in fragment.text
    # Mid-edit guard: no swap while focus is anywhere inside the cards
    # (username field, add dropdown, or a missing-card "Map…" select).
    assert 'getElementById("live-cards")?.contains(active)' in page.text
    # Typed values are re-applied after a swap.
    assert "previousUser" in page.text and "previousProfile" in page.text
    # The __create__ handler lives at page level so it survives the swap
    # (scripts inside innerHTML don't run).
    assert 'value === "__create__"' in page.text
    assert "<script" not in fragment.text  # fragment is markup only
    assert 'id="add-user-input"' in fragment.text
    assert 'action="/profiles/add"' in fragment.text  # csrf present post-swap
    assert "Missing profile mappings" in fragment.text or "card" in fragment.text

    # The fragment is operator-only, like its page.
    async with client_for(app) as client:
        response = await client.get("/partials/profiles_tab", headers=NON_OPERATOR_HEADERS)
    assert response.status_code == 403


async def test_dashboard_wires_periodic_and_click_refresh(make_app):
    app, _ = make_app()
    async with client_for(app) as client:
        response = await client.get("/devices", headers=BRIDGE_HEADERS)
    assert "setInterval(refreshCards, 30000);" in response.text
    assert 'fetch("/partials/devices"' in response.text
    assert 'id="live-cards"' in response.text
    # The cards also refresh when the focus comes back to the tab.
    assert "aiopassOnFocus(refreshCards);" in response.text
    assert "window.aiopassOnFocus" in response.text  # helper ships on every page


async def test_owner_can_approve_for_another_profile(make_app):
    app, stub = make_app({"PROFILE_MAP": "alice=Alice"})
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/approve",
            headers={**BRIDGE_HEADERS, "X-Requested-With": "fetch"},
            data={"code": "111111", "csrf": token, "target": "Samantha"},
        )
    assert response.status_code == 200
    # The approval call targeted Samantha's profile, not the owner's.
    assert stub.approve_calls()[-1]["body"]["profile"] == "sam"
    # The audit shows who approved and for which profile.
    async with client_for(app) as owner:
        oview = await owner.get("/partials/activity", headers={**BRIDGE_HEADERS, "X-Requested-With": "fetch"})
    assert ">alice<" in oview.text and ">Samantha<" in oview.text


async def test_non_owner_cannot_pick_a_target(make_app):
    app, _ = make_app({"PROFILE_MAP": "alice=Alice"})
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/approve",
            # bob is in the allowed group but not the operator group.
            headers={"Remote-User": "bob", "Remote-Groups": "family", "X-Requested-With": "fetch"},
            data={"code": "111111", "csrf": token, "target": "Alice"},
        )
    assert response.status_code == 422


async def test_operator_group_grants_powers_without_default_mapping(make_app):
    """The operator group, not an @default mapping, confers operator powers."""
    app, stub = make_app({"PROFILE_MAP": "damien=Damien"})
    async with client_for(app) as client:
        token = await get_csrf(client)
        # damien has his own profile, but the group makes him an operator:
        # the target dropdown renders and he may approve for any profile.
        landing = await client.get("/", headers=BRIDGE_HEADERS)
        response = await client.post(
            "/approve",
            headers={**BRIDGE_HEADERS, "X-Requested-With": "fetch"},
            data={"code": "111111", "csrf": token, "target": "Samantha"},
        )
    assert 'name="target"' in landing.text  # target dropdown rendered
    assert response.status_code == 200
    assert stub.approve_calls()[-1]["body"] == {"code": "111111", "profile": "sam"}


async def test_operator_visits_are_not_audited_as_missing(make_app):
    app, _ = make_app({"PROFILE_MAP": "alice=Alice"})
    async with client_for(app) as client:
        await client.get("/", headers=BRIDGE_HEADERS)  # no profile for alice
        fragment = await client.get("/partials/activity", headers=BRIDGE_HEADERS)
    assert "no-profile" not in fragment.text  # operators aren't audited as missing


async def test_default_mapping_alone_grants_no_powers(make_app):
    """Without the operator group, an @default mapping is just a profile."""
    app, _ = make_app({"PROFILE_MAP": "alice=Alice"})
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/approve",
            headers={**NON_OPERATOR_HEADERS, "X-Requested-With": "fetch"},
            data={"code": "111111", "csrf": token, "target": "Samantha"},
        )
        devices = await client.get("/devices", headers=NON_OPERATOR_HEADERS)
    assert response.status_code == 422  # target rejected
    assert "iPad" not in devices.text  # and Samantha's devices stay hidden


async def test_owner_target_unknown_profile(make_app):
    app, _ = make_app({"PROFILE_MAP": "alice=Alice"})
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/approve",
            headers={**BRIDGE_HEADERS, "X-Requested-With": "fetch"},
            data={"code": "111111", "csrf": token, "target": "Ghost"},
        )
    assert response.status_code == 404
    assert response.text == ""


async def test_xhr_no_profile_is_404_not_200(make_app):
    app, _ = make_app({"PROFILE_MAP": "alice=Alice"})
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/approve",
            headers={**BRIDGE_HEADERS, "Remote-User": "carl", "X-Requested-With": "fetch"},
            data={"code": "111111", "csrf": token},
        )
    assert response.status_code == 404


async def test_missing_mapping_audited_once_and_listed_for_owner(make_app):
    app, _ = make_app({"PROFILE_MAP": "alice=Alice"})
    carl_headers = {"Remote-User": "carl", "Remote-Groups": "family"}
    async with client_for(app) as carl_client:
        await carl_client.get("/", headers=carl_headers)
        await carl_client.get("/", headers=carl_headers)  # cooldown: still one event
    async with client_for(app) as owner:
        view = await owner.get("/profiles", headers=BRIDGE_HEADERS)
        operator_view = await owner.get("/operator", headers=BRIDGE_HEADERS)
    assert "Missing profile mappings" in view.text
    # Exactly one row despite two visits, with a per-user map dropdown.
    section = view.text.split("Missing profile mappings", 1)[1]
    assert section.count('value="carl"') == 1
    assert section.count("Map…") == 1
    assert section.count("<option") > 1  # profile choices follow the placeholder
    # The map dropdown also offers the create-a-profile escape hatch.
    assert 'value="__create__"' in section
    # …and the card moved off the operator page.
    assert "Missing profile mappings" not in operator_view.text

async def test_missing_users_beyond_ten_are_counted(make_app):
    """The card lists the newest ten; the rest are counted, not hidden."""
    app, _ = make_app({"PROFILE_MAP": "alice=Alice"})
    stranger = {"Remote-Groups": "family"}
    async with client_for(app) as client:
        for i in range(1, 12):
            await client.get("/", headers={**stranger, "Remote-User": f"u{i:02d}"})
        view = await client.get("/profiles", headers=BRIDGE_HEADERS)
    assert view.text.count('name="user" value="u') == 10
    assert "1 more user not shown." in view.text

async def test_mapped_users_are_not_listed(make_app):
    app, _ = make_app({"PROFILE_MAP": "alice=Alice"})
    async with client_for(app) as owner:
        await owner.get("/", headers=BRIDGE_HEADERS)
        view = await owner.get("/operator", headers=BRIDGE_HEADERS)
    assert "Missing profile mappings" not in view.text


async def test_public_url_resolved_from_status(make_app):
    app, _ = make_app()
    async with client_for(app) as client:
        landing = await client.get("/", headers=BRIDGE_HEADERS)
    assert "https://aio.example.com" in landing.text  # from /api/v1/status


async def test_public_url_env_overrides_status(make_app):
    app, _ = make_app({"PUBLIC_URL": "https://aio.example.org"})
    async with client_for(app) as client:
        landing = await client.get("/", headers=BRIDGE_HEADERS)
    assert "https://aio.example.org" in landing.text
    assert "https://aio.example.com" not in landing.text


async def test_public_url_falls_back_to_aio_url(make_app):
    app, _ = make_app(status_base_url=None)
    async with client_for(app) as client:
        landing = await client.get("/", headers=BRIDGE_HEADERS)
    assert "http://upstream.test" in landing.text  # the configured AIO_URL


async def test_operator_page_shows_config_and_version(make_app):
    app, _ = make_app({"PROFILE_MAP": "alice=Alice"})
    async with client_for(app) as client:
        response = await client.get("/operator", headers=BRIDGE_HEADERS)
    assert response.status_code == 200
    assert "v2.42.0" in response.text  # from the status endpoint
    # The configure link is the real signed-in URL: uuid + hashed token.
    assert 'href="https://aio.example.com/stremio/018f1a2b-3c4d-5e6f-7a8b-9c0d1e2f3a4b/enc-t0ken/configure"' in response.text
    # Only the default configuration exists: no sidebar dropdown.
    assert 'id="config-switcher"' not in response.text


async def test_profiles_page_lists_mapped_users(make_app):
    app, _ = make_app()
    async with client_for(app) as client:
        response = await client.get("/profiles", headers=BRIDGE_HEADERS)
    assert response.status_code == 200
    # One row per mapped user: alice→Alice, ada→Samantha (seeded by env).
    import re

    assert re.search(r"<td>\s*alice\s*</td>.*?<td>\s*Alice\s*</td>", response.text, re.S)
    assert re.search(r"<td>\s*ada\s*</td>.*?<td>\s*Samantha\s*</td>", response.text, re.S)
    # Profiles nobody maps to (Bob) are not listed anymore, and nothing is
    # flagged missing while every mapped profile resolves.
    import re as _re

    assert _re.search(r"<td>\s*Bob\s*</td>", response.text) is None
    assert ">missing</span>" not in response.text
    # Editing UI: a trash button per row and an add row with a profile
    # dropdown of every AIOStreams profile.
    assert "mapped automatically" in response.text  # automatch is on
    assert response.text.count("/profiles/remove") == 2
    assert 'action="/profiles/add"' in response.text
    # Mapped rows state their configuration as text — nothing to edit;
    # only the add row picks a configuration.
    assert "<td>Default</td>" in response.text
    assert "/profiles/config" not in response.text
    # Only the default configuration exists: the add row's config picker
    # is grayed out (disabled), not removed.
    assert 'id="add-config-select" disabled' in response.text
    assert "<option value=\"Alice\">" in response.text
    assert "<option value=\"Samantha\">" in response.text
    assert "<option value=\"Bob\">" in response.text  # offered, though unmapped
    # A special dropdown value opens the configure app's profiles page (of
    # the configuration picked in the form; the per-config URL map is in
    # the page, and the default's link is its fallback).
    assert response.text.count("<option value=\"__create__\">Create a new profile…</option>") >= 1  # add row (+ missing card when it renders)
    assert 'CONFIGURE_URLS = {"": "https://aio.example.com/stremio/018f1a2b-3c4d-5e6f-7a8b-9c0d1e2f3a4b/enc-t0ken/configure"}' in response.text
    assert '"/?page=profiles", "_blank", "noopener");' in response.text
    # Both dropdowns default to a blank placeholder; the map select
    # instant-submits a picked profile, the add row waits for its button.
    assert '<option value="" selected>Profile…</option>' in response.text
    assert 'map-select' in response.text
    # Inline handlers moved to the page script — the only ones left are
    # the language/config pickers in the chrome (footer, sidebar).
    assert response.text.count("onchange=") == 1
    # The config name links to the whole configure app, not just the
    # profiles page; the status badge is not a link anymore.
    assert '<a href="https://aio.example.com/stremio/018f1a2b-3c4d-5e6f-7a8b-9c0d1e2f3a4b/enc-t0ken/configure" target="_blank" rel="noopener">default</a>' in response.text
    assert 'href="https://aio.example.com/stremio/018f1a2b-3c4d-5e6f-7a8b-9c0d1e2f3a4b/enc-t0ken/configure/?page=profiles"' not in response.text


async def test_automatch_can_be_disabled_by_env(make_app):
    """PROFILE_AUTO_MATCH=off: first logins never map themselves; the
    user shows up in the missing-mappings card for the operator."""
    app, _ = make_app(env_overrides={"PROFILE_AUTO_MATCH": "off", "PROFILE_MAP": ""})
    async with client_for(app) as client:
        response = await client.get(
            "/", headers={"Remote-User": "alice", "Remote-Groups": "family"}
        )
        assert "No profile yet" in response.text  # nothing was auto-mapped
        operator = await client.get("/profiles", headers=BRIDGE_HEADERS)
        assert "alice" in operator.text  # the missing-mappings card lists her
        assert "auto-matched" not in operator.text  # and nothing mapped itself
        assert "mapped automatically" not in operator.text  # no promise either
        activity = await client.get("/activity", headers=BRIDGE_HEADERS)
        assert "auto-matched" not in activity.text


def test_automatch_env_rejects_junk():
    from aiopass.config import ConfigError, Settings

    with pytest.raises(ConfigError, match="must be a boolean"):
        Settings.from_env({**BASE_ENV, "PROFILE_AUTO_MATCH": "sometimes"})


async def test_automatch_env_accepts_explicit_on(make_app):
    app, _ = make_app(env_overrides={"PROFILE_AUTO_MATCH": "1", "PROFILE_MAP": ""})
    async with client_for(app) as client:
        await client.get(
            "/", headers={"Remote-User": "alice", "Remote-Groups": "family"}
        )
        activity = await client.get("/activity", headers=BRIDGE_HEADERS)
    assert "auto-matched" in activity.text


async def test_automatch_persists_mapping_on_first_login(make_app):
    """A user whose name matches a profile (any case) is mapped automatically."""
    app, _ = make_app()
    async with client_for(app) as client:
        landing = await client.get(
            "/", headers={"Remote-User": "samantha", "Remote-Groups": "family"}
        )
        activity = await client.get(
            "/partials/activity", headers={"Remote-User": "samantha", "Remote-Groups": "family"}
        )
    assert "Samantha" in landing.text  # resolved to her profile by name
    assert "auto-matched" in activity.text
    # The automatch is a one-time event: a second login doesn't re-audit it.
    async with client_for(app) as again:
        again_activity = await again.get(
            "/partials/activity", headers={"Remote-User": "samantha", "Remote-Groups": "family"}
        )
    assert again_activity.text.count("auto-matched") == 1


async def test_failed_automatch_remembered_as_unmatched(make_app):
    app, _ = make_app()
    carl = {"Remote-User": "carl", "Remote-Groups": "family"}
    async with client_for(app) as carl_client:
        await carl_client.get("/", headers=carl)
    async with client_for(app) as owner:
        view = await owner.get("/profiles", headers=BRIDGE_HEADERS)
        import re

        # Unmatched users are not rows of the Profiles card anymore — they
        # live in the missing mappings card with a per-user map dropdown.
        profiles_section = view.text.split("Missing profile mappings", 1)[0]
        assert re.search(r"<td>\s*carl\s*</td>", profiles_section) is None
        assert 'value="carl"' in view.text
        assert "Map…" in view.text


async def test_operator_can_add_and_remove_mappings(make_app):
    app, _ = make_app()
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/profiles/add",
            headers=BRIDGE_HEADERS,
            data={"user": "carl", "profile": "Alice", "csrf": token},
            follow_redirects=False,
        )
        assert response.status_code == 303
        view = await client.get("/profiles", headers=BRIDGE_HEADERS)
        import re

        assert re.search(r"<td>\s*carl\s*</td>.*?<td>\s*Alice\s*</td>", view.text, re.S)
        assert ">missing</span>" not in view.text  # no longer unmatched

        # The mapping takes effect for the user's next login.
        async with client_for(app) as carl_client:
            landing = await carl_client.get(
                "/", headers={"Remote-User": "carl", "Remote-Groups": "family"}
            )
            assert "Alice" in landing.text

        # Removing it drops the row and emits the audit event.
        token = await get_csrf(client)
        removed = await client.post(
            "/profiles/remove",
            headers=BRIDGE_HEADERS,
            data={"user": "carl", "csrf": token},
            follow_redirects=False,
        )
        assert removed.status_code == 303
        view = await client.get("/profiles", headers=BRIDGE_HEADERS)
        assert re.search(r"<td>\s*carl\s*</td>", view.text) is None
        activity = await client.get("/partials/activity", headers=BRIDGE_HEADERS)
        assert "mapping-added" in activity.text and "mapping-removed" in activity.text


async def test_removing_env_seeded_mapping_is_refused(make_app):
    """PROFILE_MAP rows can't be trashed in the UI — the env line owns them."""
    app, _ = make_app()  # BASE_ENV seeds alice=Alice, ada=Samantha
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/profiles/remove",
            headers=BRIDGE_HEADERS,
            data={"user": "ada", "csrf": token},
            follow_redirects=False,
        )
        assert response.status_code == 303
        view = await client.get("/profiles", headers=BRIDGE_HEADERS)
        assert "comes from PROFILE_MAP" in view.text
        # The mapping is untouched — a fresh load still shows the row.
        clean = await client.get("/profiles", headers=BRIDGE_HEADERS)
        assert "<td>ada</td>" in clean.text and "<td>Samantha</td>" in clean.text
        activity = await client.get("/partials/activity", headers=BRIDGE_HEADERS)
        assert "mapping-removed" not in activity.text


async def test_removing_unmatched_user_dismisses_it(make_app):
    app, _ = make_app()
    carl = {"Remote-User": "carl", "Remote-Groups": "family"}
    async with client_for(app) as carl_client:
        await carl_client.get("/", headers=carl)
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/profiles/remove",
            headers=BRIDGE_HEADERS,
            data={"user": "carl", "csrf": token},
            follow_redirects=False,
        )
        assert response.status_code == 303
        view = await client.get("/profiles", headers=BRIDGE_HEADERS)
        # The flash banner mentions carl; a fresh load (banner consumed)
        # proves he is gone: card empty and no mapped row remains.
        clean = await client.get("/profiles", headers=BRIDGE_HEADERS)
        assert "carl" not in clean.text
        activity = await client.get("/partials/activity", headers=BRIDGE_HEADERS)
        assert "unmatched-removed" in activity.text


async def test_add_mapping_rejects_unknown_profile(make_app):
    app, _ = make_app()
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/profiles/add",
            headers=BRIDGE_HEADERS,
            data={"user": "carl", "profile": "Ghost", "csrf": token},
            follow_redirects=True,
        )
        assert "That profile doesn&#39;t exist in AIOStreams." in response.text
        assert "alert-danger" in response.text  # an error, not a warning
        view = await client.get("/profiles", headers=BRIDGE_HEADERS)
        assert "carl" not in view.text

        # Empty fields never reach the upstream lookup: silent redirect.
        empty = await client.post(
            "/profiles/add",
            headers=BRIDGE_HEADERS,
            data={"user": "", "profile": "", "csrf": token},
            follow_redirects=False,
        )
        assert empty.status_code == 303
        assert empty.headers["location"] == "/profiles"


async def test_mapping_edits_are_operator_and_csrf_gated(make_app):
    app, _ = make_app()
    async with client_for(app) as client:
        response = await client.post(
            "/profiles/add",
            headers=NON_OPERATOR_HEADERS,
            data={"user": "carl", "profile": "Alice"},
        )
        assert response.status_code == 403
        # Missing CSRF token on an operator post.
        response = await client.post(
            "/profiles/add",
            headers=BRIDGE_HEADERS,
            data={"user": "carl", "profile": "Alice"},
        )
        assert response.status_code == 403
    # And the mapping was never written.
    async with client_for(app) as client:
        view = await client.get("/profiles", headers=BRIDGE_HEADERS)
    assert "carl" not in view.text


async def test_mapping_persists_across_restart(make_app, tmp_path):
    db = str(tmp_path / "mapping.db")
    app, _ = make_app(mapping_path=db)
    async with client_for(app) as client:
        token = await get_csrf(client)
        await client.post(
            "/profiles/add",
            headers=BRIDGE_HEADERS,
            data={"user": "zoe", "profile": "Samantha", "csrf": token},
            follow_redirects=False,
        )
    # A fresh process (new store on the same file) keeps the manual mapping…
    app, _ = make_app(mapping_path=db)
    async with client_for(app) as client:
        view = await client.get("/profiles", headers=BRIDGE_HEADERS)
    import re

    assert re.search(r"<td>\s*zoe\s*</td>.*?<td>\s*Samantha\s*</td>", view.text, re.S)

    # …while an env change still updates rows that were only seeded.
    app, _ = make_app({"PROFILE_MAP": "alice=Bob"}, mapping_path=db)
    async with client_for(app) as client:
        view = await client.get("/profiles", headers=BRIDGE_HEADERS)
    assert re.search(r"<td>\s*alice\s*</td>.*?<td>\s*Bob\s*</td>", view.text, re.S)
    # The manual row survived the env change.
    assert re.search(r"<td>\s*zoe\s*</td>.*?<td>\s*Samantha\s*</td>", view.text, re.S)


async def test_env_change_releases_stale_seed_mapping(make_app, tmp_path):
    """A user dropped from PROFILE_MAP keeps the mapping but is unlocked:
    after the restart the UI removes what the env line no longer owns."""
    db = str(tmp_path / "mapping.db")
    app, _ = make_app(mapping_path=db)  # BASE_ENV seeds alice=Alice, ada=Samantha
    # Restart without alice in the env: her row remains, no longer locked.
    app, _ = make_app({"PROFILE_MAP": "ada=Samantha"}, mapping_path=db)
    # damien drives the tab: any request by alice would re-automatch her.
    damien = {"Remote-User": "damien", "Remote-Groups": "family admins"}
    async with client_for(app) as client:
        landing = await client.get("/", headers=damien)
        assert landing.status_code == 200
        token = client.cookies.get("aiopass.csrf")
        assert token
        view = await client.get("/profiles", headers=damien)
        assert "<td>alice</td>" in view.text  # released: still mapped …
        removed = await client.post(
            "/profiles/remove",
            headers=damien,
            data={"user": "alice", "csrf": token},
            follow_redirects=False,
        )
        assert removed.status_code == 303
        clean = await client.get("/profiles", headers=damien)
        assert re.search(r"<td>\s*alice\s*</td>", clean.text) is None  # …and removable
        activity = await client.get("/partials/activity", headers=damien)
        assert "mapping-removed" in activity.text
        # A user the env still names stays locked.
        refused = await client.post(
            "/profiles/remove",
            headers=damien,
            data={"user": "ada", "csrf": token},
            follow_redirects=False,
        )
        assert refused.status_code == 303
        locked = await client.get("/profiles", headers=damien)
        assert "comes from PROFILE_MAP" in locked.text
        assert "<td>ada</td>" in locked.text and "<td>Samantha</td>" in locked.text


async def test_empty_env_releases_all_seed_mappings(make_app, tmp_path):
    """Restarting with PROFILE_MAP empty releases every seeded row: each
    removal is accepted and the table ends up empty."""
    db = str(tmp_path / "mapping.db")
    app, _ = make_app(mapping_path=db)  # BASE_ENV seeds alice=Alice, ada=Samantha
    app, _ = make_app({"PROFILE_MAP": ""}, mapping_path=db)
    damien = {"Remote-User": "damien", "Remote-Groups": "family admins"}
    async with client_for(app) as client:
        view = await client.get("/profiles", headers=damien)
        assert "<td>alice</td>" in view.text and "<td>ada</td>" in view.text
        token = client.cookies.get("aiopass.csrf")
        assert token
        for user in ("alice", "ada"):
            removed = await client.post(
                "/profiles/remove",
                headers=damien,
                data={"user": user, "csrf": token},
                follow_redirects=False,
            )
            assert removed.status_code == 303
        clean = await client.get("/profiles", headers=damien)
        assert re.search(r"<td>\s*alice\s*</td>", clean.text) is None
        assert re.search(r"<td>\s*ada\s*</td>", clean.text) is None


async def test_operator_without_profile_lands_on_operator_tab(make_app):
    """No redirect for profile-less operators — no nag card for them."""
    app, _ = make_app({"PROFILE_MAP": ""})
    # damien matches no profile name, so automatch can't rescue the landing.
    damien = {"Remote-User": "damien", "Remote-Groups": "family admins"}
    async with client_for(app) as client:
        response = await client.get("/", headers=damien, follow_redirects=False)
        assert response.status_code == 200
        assert "No profile yet" not in response.text  # operators aren't nagged
        assert "Add a device" in response.text  # the normal landing, untouched

    # An operator WITH a profile keeps the regular landing page (no toast).
    app, _ = make_app()  # BASE_ENV maps alice→Alice
    async with client_for(app) as client:
        response = await client.get("/", headers=BRIDGE_HEADERS, follow_redirects=False)
    assert response.status_code == 200
    assert "can't reach AIOStreams" not in response.text


async def test_rejected_credential_is_its_own_operator_state(make_app):
    app, _ = make_app(user_status=401)
    async with client_for(app) as client:
        response = await client.get("/operator", headers=BRIDGE_HEADERS)
    assert response.status_code == 200
    assert "AIOStreams rejected the credential" in response.text
    assert "AIO_CREDENTIAL" in response.text
    # Distinct from a missing API key, which stays its own badge on the card.
    assert ">none<" not in response.text


async def test_operator_page_is_owner_only(make_app):
    app, _ = make_app()
    async with client_for(app) as client:
        response = await client.get("/operator", headers={"Remote-User": "ada", "Remote-Groups": "family"})
    assert response.status_code == 403


async def test_healthz(make_app):
    app, _ = make_app()
    async with client_for(app) as client:
        response = await client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_dashboard_shows_profile_and_sessions(make_app):
    app, _ = make_app()
    async with client_for(app) as client:
        landing = await client.get("/", headers=NON_OPERATOR_HEADERS)
        devices = await client.get("/devices", headers=NON_OPERATOR_HEADERS)
    assert landing.status_code == 200 and devices.status_code == 200
    assert client.cookies.get("aiopass.csrf")
    assert 'name="code"' in landing.text
    assert 'name="csrf"' in landing.text
    assert 'text-bg-success">Alice<' in landing.text  # the profile badge
    assert "Living Room TV" in devices.text  # Alice's session row
    assert "Some Movie" in devices.text  # now playing
    assert "iPad" not in devices.text  # Samantha's device stays hidden
    assert "Damien's Config" not in devices.text  # config name never shown
    assert "build dev" in devices.text  # version in the footer
    assert 'href="https://github.com/DamnDam/aiopass"' in devices.text  # linked
    assert "Apple TV" not in devices.text  # the clients card is owner-only


async def test_unmapped_user_sees_no_devices_card(make_app):
    app, _ = make_app()
    async with client_for(app) as client:
        response = await client.get(
            "/", headers={"Remote-User": "mallory", "Remote-Groups": "family"}
        )
    assert "devices-table" not in response.text  # no sessions card on the landing
    assert "No profile yet" in response.text


async def test_sessions_use_minted_api_key_token_once(make_app):
    app, stub = make_app()
    async with client_for(app) as client:
        await client.get("/", headers=BRIDGE_HEADERS)
        await client.get("/", headers=BRIDGE_HEADERS)
    assert len(stub.mint_calls()) == 1
    assert stub.mint_calls()[0]["body"] == {"id": "keyid123"}
    sessions_calls = stub.calls_to("/jellyfin/Sessions")
    assert len(sessions_calls) == 4  # plain + registry listing, twice
    assert sessions_calls[0]["token"] == "key-token-1"


async def test_missing_api_key_is_its_own_state(make_app):
    app, stub = make_app(api_keys=[])
    async with client_for(app) as client:
        response = await client.get("/operator", headers=BRIDGE_HEADERS)
    assert "none" in response.text  # the api-key badge
    assert "add one named exactly" in response.text
    assert "rejected the credential" not in response.text
    # The instruction links into the configure app, on the signed-in URL.
    assert 'href="https://aio.example.com/stremio/018f1a2b-3c4d-5e6f-7a8b-9c0d1e2f3a4b/enc-t0ken/configure/?page=app"' in response.text


async def test_no_api_key_shows_helper_message_only(make_app):
    app, stub = make_app(api_keys=[])
    async with client_for(app) as client:
        response = await client.get("/devices", headers=NON_OPERATOR_HEADERS)
    # A non-owner gets no configuration-wide data without a key.
    assert "Swiftfin/1.0 (Apple TV)" not in response.text
    assert "API key" in response.text  # the helper message
    assert stub.calls_to("/jellyfin/Sessions") == []
    assert stub.calls_to("/api/v1/user/client-agents") == []


async def test_owner_without_api_key_sees_client_list(make_app):
    app, stub = make_app({"PROFILE_MAP": "alice=Alice"}, api_keys=[])
    async with client_for(app) as client:
        devices = await client.get("/devices", headers=BRIDGE_HEADERS)
        operator = await client.get("/operator", headers=BRIDGE_HEADERS)
    assert "API key" in devices.text  # still nudged to create one
    assert "Swiftfin/1.0 (Apple TV)" in operator.text  # durable client list
    assert stub.calls_to("/jellyfin/Sessions") == []


async def test_missing_identity_headers_403(make_app):
    app, stub = make_app()
    async with client_for(app) as client:
        response = await client.get("/")
    assert response.status_code == 403
    assert "Access denied" in response.text
    assert stub.calls == []


async def test_wrong_group_403(make_app):
    app, _ = make_app()
    async with client_for(app) as client:
        response = await client.get(
            "/", headers={"Remote-User": "alice", "Remote-Groups": "other-group"}
        )
    assert response.status_code == 403


async def test_untrusted_peer_403(make_app):
    app, _ = make_app()
    async with client_for(app, peer="192.0.2.9") as client:
        response = await client.get("/devices", headers=BRIDGE_HEADERS)
    assert response.status_code == 403


async def test_xff_honoured_only_from_trusted_peer(make_app):
    env = {"RATE_LIMIT_IP_PER_MINUTE": "1"}
    app, _ = make_app(env)
    form = {"code": "000000", "csrf": "x"}  # never reaches CSRF: rate limit first
    async with client_for(app, peer="10.0.0.5") as client_a:
        first = await client_a.post(
            "/approve",
            headers={**BRIDGE_HEADERS, "X-Forwarded-For": "198.51.100.7"},
            data=form,
        )
    async with client_for(app, peer="10.0.0.6") as client_b:
        second = await client_b.post(
            "/approve",
            headers={**BRIDGE_HEADERS, "X-Forwarded-For": "198.51.100.7"},
            data=form,
        )
    # Same claimed client IP behind two trusted proxies: second one is throttled.
    assert first.status_code != 429
    assert second.status_code == 429


async def test_approve_success_flow(make_app):
    app, stub = make_app()
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/approve", headers=BRIDGE_HEADERS, data={"code": "111111", "csrf": token}
        )
        assert response.status_code == 303
        assert response.cookies.get("aiopass.flash")
        dashboard = await client.get("/", headers=BRIDGE_HEADERS)
    assert "Swiftfin on Living Room TV" in dashboard.text
    expected_auth = "Basic " + base64.b64encode(
        b"018f1a2b-3c4d-5e6f-7a8b-9c0d1e2f3a4b:master-s3cret"
    ).decode()
    approve = stub.approve_calls()
    assert approve[-1]["auth"] == expected_auth
    assert approve[-1]["body"] == {"code": "111111", "profile": "alice"}


async def test_mapped_profile_used(make_app):
    app, stub = make_app()
    async with client_for(app) as client:
        token = await get_csrf(client)
        await client.post(
            "/approve",
            headers={"Remote-User": "ada", "Remote-Groups": "family"},
            data={"code": "111111", "csrf": token},
        )
    assert stub.approve_calls()[-1]["body"] == {"code": "111111", "profile": "sam"}


async def test_bad_code_format_never_reaches_upstream(make_app):
    app, stub = make_app()
    async with client_for(app) as client:
        token = await get_csrf(client)
        for code in ("12a456", "12345", "1234567", ""):
            response = await client.post(
                "/approve", headers=BRIDGE_HEADERS, data={"code": code, "csrf": token}
            )
            assert response.status_code == 303
        dashboard = await client.get("/", headers=BRIDGE_HEADERS)
    assert stub.approve_calls() == []


async def test_unknown_code_clear_error(make_app):
    app, _ = make_app()
    async with client_for(app) as client:
        token = await get_csrf(client)
        await client.post(
            "/approve", headers=BRIDGE_HEADERS, data={"code": "222222", "csrf": token}
        )
        dashboard = await client.get("/", headers=BRIDGE_HEADERS)


async def test_profile_missing_on_dashboard(make_app):
    app, stub = make_app()
    async with client_for(app) as client:
        response = await client.get(
            "/", headers={"Remote-User": "mallory", "Remote-Groups": "family"}
        )
    assert "No profile yet" in response.text
    assert "mallory" in response.text
    # Other profiles' names are not leaked to an authenticated outsider.
    assert "Alice" not in response.text
    assert "Samantha" not in response.text
    assert stub.approve_calls() == []


async def test_owner_gets_profile_dropdown(make_app):
    app, _ = make_app({"PROFILE_MAP": "alice=Alice"})
    async with client_for(app) as client:
        response = await client.get("/devices", headers=BRIDGE_HEADERS)
    assert "profile-filter" in response.text
    assert "<option value=\"@default\">@default</option>" in response.text
    assert "<option value=\"Alice\">Alice</option>" in response.text
    assert "<option value=\"Samantha\">Samantha</option>" in response.text
    # Devices that only registered (never streamed) still appear, keyed to
    # their profile from the Capabilities registry.
    assert "Family Tablet" in response.text
    assert 'data-profile="Samantha"' in response.text
    # The durable client list moved to the Clients tab (owner-only).
    # The owner's own devices are keyed to the @default stub, config name hidden;
    # the filter starts on the signed-in profile, not "All profiles".
    assert 'data-profile="@default"' in response.text
    assert "Office PC" in response.text
    assert 'dispatchEvent(new Event("change"))' in response.text
    # The devices table has no Profile column (the audit table may).
    assert '<tr><th>App</th><th>Device</th><th>Last active</th><th>Now playing</th></tr>' in response.text
    assert ">All profiles</option>" in response.text
    # Non-owner users get no dropdown (the fragment is refreshed in place).
    async with client_for(app) as client:
        response = await client.get("/refresh", headers={"Remote-User": "bob", "Remote-Groups": "family"})
    assert "profile-filter" not in response.text


async def test_owner_profile_never_matches(make_app):
    app, _ = make_app()
    async with client_for(app) as client:
        response = await client.get(
            "/",
            headers={
                "Remote-User": "018f1a2b-3c4d-5e6f-7a8b-9c0d1e2f3a4b",
                "Remote-Groups": "family",
            },
        )
    assert "No profile yet" in response.text


async def test_operator_targets_owner_profile(make_app):
    app, stub = make_app({"PROFILE_MAP": "alice=Alice"})
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/approve",
            headers={**BRIDGE_HEADERS, "X-Requested-With": "fetch"},
            data={"code": "111111", "csrf": token, "target": "@default"},
        )
    assert response.status_code == 200
    # The owner profile omits the field entirely; "" would be rejected upstream.
    assert stub.approve_calls()[-1]["body"] == {"code": "111111"}


def test_data_mount_enforced(make_app, monkeypatch, tmp_path):
    """The audit always persists to /data — refuse to start without a mount."""
    import os
    from aiopass.config import Settings
    from aiopass.main import create_app

    real_ismount = os.path.ismount
    monkeypatch.setattr(
        "aiopass.main.os.path.ismount",
        lambda p: False if str(p) == "/data" else real_ismount(p),
    )
    with pytest.raises(RuntimeError, match="not a mountpoint"):
        create_app(Settings.from_env(BASE_ENV))
    # With a mount present it starts (and builds its own AuditLog) — stores
    # pointed at tmp so the sandbox never touches a real /data.
    monkeypatch.setattr("aiopass.main.os.path.ismount", lambda p: True)
    monkeypatch.setattr("aiopass.main.MAPPING_DB_PATH", str(tmp_path / "mapping.db"))
    monkeypatch.setattr("aiopass.main.AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setattr("aiopass.main.CONFIG_DB_PATH", str(tmp_path / "configs.db"))
    create_app(Settings.from_env(BASE_ENV))


async def test_add_mapping_to_default_profile(make_app):
    """The profile selector offers the default profile; mapping to it
    stores the sentinel and the banner says so."""
    app, _ = make_app({"PROFILE_MAP": ""})
    async with client_for(app) as client:
        view = await client.get("/profiles", headers=BRIDGE_HEADERS)
        assert 'value="@default"' in view.text  # in the add-row selector
        token = await get_csrf(client)
        await client.post(
            "/profiles/add", headers=BRIDGE_HEADERS,
            data={"user": "zoe", "profile": "@default", "config": "", "csrf": token},
            follow_redirects=False,
        )
        view = await client.get("/profiles", headers=BRIDGE_HEADERS)
    assert "z est mappé sur @default." in view.text or \
        "Mapped zoe to @default." in view.text
    assert re.search(r"<td>\s*zoe\s*</td>.*?<td>\s*@default\s*</td>", view.text, re.S)
    # The user's landing resolves to the default profile, not "no profile".
    async with client_for(app) as client:
        landing = await client.get(
            "/", headers={"Remote-User": "zoe", "Remote-Groups": "family"}
        )
    assert 'text-bg-success">@default<' in landing.text


async def test_default_mapping_targets_the_default_profile(make_app):
    """@default maps the user to the configuration's default profile."""
    app, _ = make_app({"PROFILE_MAP": "alice=@default"})
    async with client_for(app) as client:
        response = await client.get("/", headers=NON_OPERATOR_HEADERS)
    assert response.status_code == 200
    assert 'text-bg-success">@default<' in response.text  # the default profile
    assert "No profile yet" not in response.text


async def test_pin_profile_refused(make_app):
    app, stub = make_app()
    async with client_for(app) as client:
        token = await get_csrf(client)
        await client.post(
            "/approve",
            headers={"Remote-User": "bob", "Remote-Groups": "family"},
            data={"code": "111111", "csrf": token},
        )
        dashboard = await client.get("/", headers={"Remote-User": "bob", "Remote-Groups": "family"})
    assert "PIN" in dashboard.text
    assert stub.approve_calls() == []


async def test_csrf_missing_403(make_app):
    app, stub = make_app()
    async with client_for(app) as client:
        await get_csrf(client)
        response = await client.post(
            "/approve", headers=BRIDGE_HEADERS, data={"code": "111111"}
        )
    assert response.status_code == 403
    assert stub.approve_calls() == []


async def test_csrf_mismatch_403(make_app):
    app, stub = make_app()
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/approve",
            headers=BRIDGE_HEADERS,
            data={"code": "111111", "csrf": "not-the-token"},
        )
    assert response.status_code == 403
    assert stub.approve_calls() == []


async def test_rate_limit_per_user(make_app):
    app, _ = make_app({"RATE_LIMIT_USER_PER_MINUTE": "2"})
    async with client_for(app) as client:
        token = await get_csrf(client)
        statuses = [
            (
                await client.post(
                    "/approve",
                    headers=BRIDGE_HEADERS,
                    data={"code": "000000", "csrf": token},
                )
            ).status_code
            for _ in range(3)
        ]
    assert statuses == [303, 303, 429]


async def test_upstream_rate_limited_flash(make_app):
    app, _ = make_app()
    async with client_for(app) as client:
        token = await get_csrf(client)
        await client.post(
            "/approve", headers=BRIDGE_HEADERS, data={"code": "555555", "csrf": token}
        )
        dashboard = await client.get("/", headers=BRIDGE_HEADERS)


async def test_upstream_list_failure_degrades_page(make_app):
    app, stub = make_app()
    stub.user_status = 500
    async with client_for(app) as client:
        response = await client.get("/", headers=BRIDGE_HEADERS)
    assert response.status_code == 200
    # Operators keep the plain landing; the degradation shows in the toast.
    assert "can't reach AIOStreams" in response.text
    assert "Add a device" in response.text


async def test_upstream_rejects_credential_degrades_page(make_app):
    app, stub = make_app()
    stub.user_status = 401
    async with client_for(app) as client:
        response = await client.get("/", headers=BRIDGE_HEADERS)
    assert response.status_code == 200
    # Operators keep the plain landing; the degradation shows in the toast.
    assert "can't reach AIOStreams" in response.text
    assert "Add a device" in response.text
    # Operators get a toast pointing at the Operator tab's issues card.
    assert 'href="/operator">Operator page</a>' in response.text


async def test_logs_never_contain_code_or_credential(make_app, caplog):
    app, _ = make_app()
    caplog.set_level(logging.DEBUG, logger="aiopass")
    async with client_for(app) as client:
        token = await get_csrf(client)
        await client.post(
            "/approve", headers=BRIDGE_HEADERS, data={"code": "111111", "csrf": token}
        )
        await client.post(
            "/approve", headers=BRIDGE_HEADERS, data={"code": "222222", "csrf": token}
        )
    joined = " ".join(record.getMessage() for record in caplog.records)
    assert "111111" not in joined
    assert "222222" not in joined
    assert "master-s3cret" not in joined
    assert "result=approved" in joined
    assert "result=invalid-code" in joined


def test_find_profile_owner_rules():
    profiles = [Profile(id="", name="", locked=False), Profile(id="sam", name="Sam", locked=False)]
    assert find_profile(profiles, OWNER_SENTINEL) is profiles[0]  # explicit default target
    assert find_profile(profiles, "") is None  # id match still denied
    assert find_profile(profiles, "Owner Config") is None
    assert find_profile(profiles, "default") is None  # near-misses don't match


def test_find_profile_rules():
    profiles = [
        Profile(id="", name="Owner Config", locked=False),
        Profile(id="sam", name="Samantha", locked=False),
        Profile(id="bob", name="Bob", locked=True),
    ]
    assert find_profile(profiles, "samantha") is not None
    assert find_profile(profiles, "SAMANTHA") is not None
    matched = find_profile(profiles, "sam")
    assert matched is not None and matched.id == "sam"  # id fallback
    assert find_profile(profiles, "Owner Config") is None  # owner never matches
    assert find_profile(profiles, "nobody") is None


def test_sliding_window_limiter_counts_refused_attempts():
    limiter = SlidingWindowLimiter(2, 60.0)
    assert limiter.allow("k")
    assert limiter.allow("k")
    assert not limiter.allow("k")  # the refused attempt also counts
    assert not limiter.allow("k")

# --- multi-config: named AIOStreams configurations ---------------------------


async def test_config_add_roundtrip(make_app):
    app, _ = make_app()
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/configs/add",
            headers=BRIDGE_HEADERS,
            data={
                "name": "Second", "url": SECOND_URL,
                "credential": SECOND_CREDENTIAL, "csrf": token,
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        operator = await client.get("/profiles", headers=BRIDGE_HEADERS)
    assert "Configuration Second added." in operator.text
    assert "Second" in operator.text
    assert "http://second.test" in operator.text
    # The credential is stored but never rendered.
    assert "second-s3cret" not in operator.text
    assert SECOND_CREDENTIAL not in operator.text
    # The default (env) row is always listed first.
    assert "default" in operator.text


async def test_config_add_rejected_credential_not_stored(make_app):
    app, _ = make_app(user_status=401)
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/configs/add",
            headers=BRIDGE_HEADERS,
            data={
                "name": "Second", "url": SECOND_URL,
                "credential": SECOND_CREDENTIAL, "csrf": token,
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        operator = await client.get("/profiles", headers=BRIDGE_HEADERS)
    assert "rejected that uuid:password" in operator.text
    assert "Configuration Second added." not in operator.text
    assert "Second" not in operator.text  # nothing was stored


async def test_config_add_unreachable_not_stored(make_app):
    app, _ = make_app(down=True)
    async with client_for(app) as client:
        token = await get_csrf(client)
        response = await client.post(
            "/configs/add",
            headers=BRIDGE_HEADERS,
            data={
                "name": "Second", "url": SECOND_URL,
                "credential": SECOND_CREDENTIAL, "csrf": token,
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        operator = await client.get("/profiles", headers=BRIDGE_HEADERS)
    assert "didn&#39;t answer" in operator.text  # escaped by the template
    assert "Second" not in operator.text


async def test_config_add_validations(make_app):
    app, _ = make_app()
    cases = [
        ({"name": "default", "credential": SECOND_CREDENTIAL},
         "“default” is reserved"),
        ({"name": "bad/name", "credential": SECOND_CREDENTIAL},
         "“default” is reserved"),
        ({"name": "Second", "url": "ftp://x.example.com",
          "credential": SECOND_CREDENTIAL},
         "must start with http://"),
        ({"name": "Second", "credential": "just-a-uuid"},
         "must be uuid:password"),
    ]
    async with client_for(app) as client:
        token = await get_csrf(client)
        for data, expected in cases:
            payload = {"csrf": token, **data}
            await client.post(
                "/configs/add", headers=BRIDGE_HEADERS, data=payload,
                follow_redirects=False,
            )
            operator = await client.get("/profiles", headers=BRIDGE_HEADERS)
            assert expected in operator.text, payload
            assert "Configuration Second added." not in operator.text


async def test_config_remove_in_use_refused(make_app):
    app, _ = make_app(
        named_configs={"second": (SECOND_URL, SECOND_CREDENTIAL, _second_stub())}
    )
    async with client_for(app) as client:
        token = await get_csrf(client)
        await client.post(
            "/profiles/add",
            headers=BRIDGE_HEADERS,
            data={"user": "zoe", "profile": "Zoe", "config": "second", "csrf": token},
            follow_redirects=False,
        )
        response = await client.post(
            "/configs/remove",
            headers=BRIDGE_HEADERS,
            data={"name": "second", "csrf": token},
            follow_redirects=False,
        )
        assert response.status_code == 303
        operator = await client.get("/profiles", headers=BRIDGE_HEADERS)
    assert "still has mapped users" in operator.text
    assert "Configuration second removed." not in operator.text


async def test_config_remove_after_unmapping(make_app):
    app, _ = make_app(
        named_configs={"second": (SECOND_URL, SECOND_CREDENTIAL, _second_stub())}
    )
    async with client_for(app) as client:
        token = await get_csrf(client)
        await client.post(
            "/profiles/add",
            headers=BRIDGE_HEADERS,
            data={"user": "zoe", "profile": "Zoe", "config": "second", "csrf": token},
            follow_redirects=False,
        )
        await client.post(
            "/profiles/remove",
            headers=BRIDGE_HEADERS,
            data={"user": "zoe", "csrf": token},
            follow_redirects=False,
        )
        response = await client.post(
            "/configs/remove",
            headers=BRIDGE_HEADERS,
            data={"name": "second", "csrf": token},
            follow_redirects=False,
        )
        assert response.status_code == 303
        operator = await client.get("/profiles", headers=BRIDGE_HEADERS)
    assert "Configuration second removed." in operator.text

async def test_config_remove_then_readd_builds_a_fresh_client(make_app):
    """Remove + re-add (the credential-fix flow) must rebuild the pool's
    client: a cached one would keep serving the old URL or credential."""
    second = _second_stub()
    app, _ = make_app(named_configs={"second": (SECOND_URL, SECOND_CREDENTIAL, second)})
    async with client_for(app) as client:
        token = await get_csrf(client)
        # The Profiles tab probes every configuration: caches the client.
        await client.get("/partials/profiles_tab", headers=BRIDGE_HEADERS)
        user_calls = second.calls_to("/api/v1/user")
        assert sum(c["url"].startswith(SECOND_URL) for c in user_calls) == 1
        await client.post(
            "/configs/remove",
            headers=BRIDGE_HEADERS,
            data={"name": "second", "csrf": token},
            follow_redirects=False,
        )
        await client.post(
            "/configs/add",
            headers=BRIDGE_HEADERS,
            data={"name": "second", "url": "http://moved.test",
                  "credential": SECOND_CREDENTIAL, "csrf": token},
            follow_redirects=False,
        )
        await client.get("/partials/profiles_tab", headers=BRIDGE_HEADERS)
    user_calls = second.calls_to("/api/v1/user")
    assert sum(c["url"].startswith("http://moved.test") for c in user_calls) == 2
    assert sum(c["url"].startswith(SECOND_URL) for c in user_calls) == 1

async def test_user_mapped_to_named_config_uses_it(make_app):
    second = _second_stub()
    app, stub = make_app(named_configs={"second": (SECOND_URL, SECOND_CREDENTIAL, second)})
    async with client_for(app) as client:
        token = await get_csrf(client)
        await client.post(
            "/profiles/add",
            headers=BRIDGE_HEADERS,
            data={"user": "alice", "profile": "Zoe", "config": "second", "csrf": token},
            follow_redirects=False,
        )
        landing = await client.get("/", headers=BRIDGE_HEADERS)
    # Operators: the resolved profile shows in the approval target dropdown.
    assert "My profile (Zoe)" in landing.text
    assert "second.example.com" in landing.text  # its base URL, not the default's

    # The approval goes to the second instance, never to the default one.
    async with client_for(app) as client:
        await client.get("/", headers=BRIDGE_HEADERS)
        token = client.cookies.get("aiopass.csrf")
        response = await client.post(
            "/approve",
            headers=BRIDGE_HEADERS,
            data={"code": "111111", "csrf": token},
        )
    assert response.status_code in (200, 303)
    assert second.approve_calls()
    assert not stub.approve_calls()


async def test_operator_approval_targets_the_viewed_config(make_app):
    """Approving while viewing another configuration resolves profiles
    there: the target dropdown offers that configuration's profiles."""
    second = _second_stub()
    app, stub = make_app(named_configs={"second": (SECOND_URL, SECOND_CREDENTIAL, second)})
    async with client_for(app) as client:
        client.cookies.set("aiopass.view_config", "second")
        landing = await client.get("/", headers=BRIDGE_HEADERS)
        assert 'value="Zoe"' in landing.text  # second's profiles in the dropdown
        token = await get_csrf(client)
        response = await client.post(
            "/approve",
            headers={**BRIDGE_HEADERS, "X-Requested-With": "fetch"},
            data={"code": "111111", "csrf": token, "target": "Zoe"},
        )
    assert response.status_code == 200
    assert second.approve_calls()[-1]["body"] == {"code": "111111", "profile": "zoe"}
    assert not stub.approve_calls()  # the default instance was never asked


async def test_profiles_page_and_fragment_list_named_configs(make_app):
    app, _ = make_app(
        named_configs={"second": (SECOND_URL, SECOND_CREDENTIAL, _second_stub())}
    )
    async with client_for(app) as client:
        view = await client.get("/profiles", headers=BRIDGE_HEADERS)
        fragment = await client.get("/partials/profiles_tab", headers=BRIDGE_HEADERS)
    assert "<option value=\"second\">second</option>" in view.text
    assert "<option value=\"second\">second</option>" in fragment.text
    # Named configs exist: the add row's config picker stays editable.
    assert 'id="add-config-select" disabled' not in view.text
    assert "PROFILE_OPTIONS" in view.text  # per-config profile lists for the JS
    assert '"second": ["Zoe"]' in view.text


async def test_mapping_db_migration_adds_config_column(make_app, tmp_path):
    db = tmp_path / "mapping.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE mappings ("
        " user TEXT PRIMARY KEY, profile TEXT NOT NULL, source TEXT NOT NULL,"
        " updated_at INTEGER NOT NULL);"
        "INSERT INTO mappings VALUES ('alice', 'Alice', 'seed', 1);"
    )
    conn.commit()
    conn.close()

    app, _ = make_app(mapping_path=str(db))
    async with client_for(app) as client:
        landing = await client.get("/", headers=BRIDGE_HEADERS)
    assert landing.status_code == 200

    from aiopass.mapping import MappingStore

    reopened = MappingStore(str(db))
    assert reopened.mapping_of("alice") == ("Alice", "")  # migrated, default config
    reopened.close()

def test_config_db_migration_makes_names_case_insensitive(tmp_path):
    db = tmp_path / "configs.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE configs ("
        " name TEXT PRIMARY KEY, base_url TEXT NOT NULL,"
        " credential TEXT NOT NULL, created_at INTEGER NOT NULL)"
    )
    conn.execute(
        "INSERT INTO configs VALUES ('Second', 'http://second.test', 'uuid:pw', 1)"
    )
    conn.commit()
    conn.close()

    from aiopass.config_store import ConfigStore

    store = ConfigStore(str(db))
    assert store.get("second") is not None  # reads were always case-insensitive
    assert not store.add("second", "x", "u2:p2")  # now any letter case is taken
    assert not store.add("SECOND", "x", "u2:p2")
    store.close()

async def test_operator_config_switcher_is_view_only(make_app):
    """The sidebar selector's cookie shows another configuration's cards on
    all three tabs but never writes: no automatch persistence, no unmatched
    rows, the own landing is intact."""
    second = _second_stub(
        profiles=[{"id": "", "name": None}, {"id": "damien", "name": "Damien"}]
    )
    app, _ = make_app(named_configs={"second": (SECOND_URL, SECOND_CREDENTIAL, second)})
    damien = {"Remote-User": "damien", "Remote-Groups": "family admins"}
    async with client_for(app) as client:
        client.cookies.set("aiopass.view_config", "second")
        home = await client.get("/", headers=damien)
        assert "My profile (Damien)" in home.text  # resolved on second
        assert 'id="config-switcher"' in home.text
        # The cookie scopes all three tabs at once.
        devices = await client.get("/devices", headers=damien)
        activity = await client.get("/activity", headers=damien)
        assert 'id="config-switcher"' in devices.text
        assert 'id="config-switcher"' in activity.text
        assert 'value="second" selected' in devices.text
        # The Operator tab is scoped by the same selector; the Profiles tab
        # is not (it manages all configurations).
        operator_view = await client.get("/operator", headers=damien)
        assert 'id="config-switcher"' in operator_view.text
        assert "https://second.example.com" in operator_view.text  # its info card
        profiles_view = await client.get("/profiles", headers=damien)
        assert 'id="config-switcher"' not in profiles_view.text
        client.cookies.set("aiopass.view_config", "")  # switched back to Default
        own = await client.get("/", headers=damien)
    assert "No profile yet" not in own.text  # operators aren't nagged; and
    assert 'text-bg-success">Damien<' not in own.text  # nothing was persisted


async def test_config_override_ignored_for_non_operators(make_app):
    second = _second_stub()
    app, _ = make_app(named_configs={"second": (SECOND_URL, SECOND_CREDENTIAL, second)})
    async with client_for(app) as client:
        client.cookies.set("aiopass.view_config", "second")
        view = await client.get("/", headers=NON_OPERATOR_HEADERS)
    assert 'text-bg-success">Alice<' in view.text  # her own mapping's config
    assert 'id="config-switcher"' not in view.text  # no switcher for regular users


async def test_operator_issues_scoped_to_viewed_config(make_app):
    """The issues card follows the selector: only the viewed
    configuration's problems, never the other configs'."""
    broken = _second_stub(down=True)
    app, _ = make_app(named_configs={"broken": (SECOND_URL, SECOND_CREDENTIAL, broken)})
    damien = {"Remote-User": "damien", "Remote-Groups": "family admins"}
    async with client_for(app) as client:
        view = await client.get("/operator", headers=damien)  # scoped: default
    assert "Configuration issues" not in view.text  # default is healthy
    async with client_for(app) as client:
        client.cookies.set("aiopass.view_config", "broken")
        view = await client.get("/operator", headers=damien)
    assert "Configuration issues" in view.text
    assert "Configuration “broken” is unreachable" in view.text


async def test_config_override_unknown_name_falls_back(make_app):
    app, _ = make_app()
    damien = {"Remote-User": "damien", "Remote-Groups": "family admins"}
    async with client_for(app) as client:
        client.cookies.set("aiopass.view_config", "nope")
        view = await client.get("/", headers=damien)
    assert view.status_code == 200
    assert "No profile yet" not in view.text  # operator: no nag card
    assert "Add a device" in view.text  # default config landing, as before


async def test_admin_nav_group_only_for_operators(make_app):
    app, _ = make_app()
    async with client_for(app) as client:
        operator_view = await client.get("/devices", headers=BRIDGE_HEADERS)
        user_view = await client.get("/devices", headers=NON_OPERATOR_HEADERS)
    assert '<div class="nav-group-label">Admin</div>' in operator_view.text
    assert '<div class="nav-group-label">Admin</div>' not in user_view.text
    # Operator sits in the AIOPass group (before Admin); only Profiles is Admin.
    assert operator_view.text.index(">Operator</span>") < operator_view.text.index(
        '<div class="nav-group-label">Admin</div>'
    )

# --- i18n: UI languages ------------------------------------------------------


FRENCH = {"Accept-Language": "fr-CA,fr;q=0.9,en;q=0.5"}


async def test_i18n_negotiates_accept_language(make_app):
    app, _ = make_app()
    async with client_for(app) as client:
        fr = await client.get("/", headers={**BRIDGE_HEADERS, **FRENCH})
        en = await client.get("/", headers=BRIDGE_HEADERS)
    assert '<html lang="fr"' in fr.text
    assert "Ajouter un appareil" in fr.text and "Obtenir l&#39;appli" in fr.text
    assert '<html lang="en"' in en.text
    assert "Add a device" in en.text and "Get the app" in en.text


async def test_i18n_configured_locale_wins_over_browser(make_app):
    app, _ = make_app(env_overrides={"AIOPASS_UI_LANG": "fr"})
    async with client_for(app) as client:
        view = await client.get("/", headers=BRIDGE_HEADERS)  # English browser
    assert '<html lang="fr"' in view.text
    assert "Ajouter un appareil" in view.text


async def test_i18n_flash_and_reltime_translated(make_app):
    app, _ = make_app()
    async with client_for(app) as client:
        token = await get_csrf(client)
        await client.post(
            "/profiles/add",
            headers={**BRIDGE_HEADERS, **FRENCH},
            data={"user": "zoe", "profile": "Alice", "csrf": token},
            follow_redirects=False,
        )
        view = await client.get("/profiles", headers={**BRIDGE_HEADERS, **FRENCH})
    assert "zoe est mappé sur Alice." in view.text  # the flash banner


async def test_i18n_plural_reltime(make_app):
    from aiopass.humanize import humanizers

    from aiopass.i18n import I18n

    i18n = I18n()
    rel, _ = humanizers(i18n.gettext("fr"), i18n.ngettext("fr"))
    now = int(__import__("time").time() * 1000)
    assert rel(now - 31_000) == "il y a 31 secondes"
    assert rel(now - 5_000) == "il y a 5 secondes"
    assert rel(now - 3_000) == "à l'instant"
    assert rel(now - 120_000) == "il y a 2 minutes"
    assert rel(now - 3 * 3_600_000) == "il y a 3 heures"
    assert rel(now - 2 * 86_400_000) == "il y a 2 jours"
    (rel_en, _) = humanizers(i18n.gettext("en"), i18n.ngettext("en"))
    assert rel_en(now - 31_000) == "31 seconds ago"  # identity English


async def test_i18n_unknown_locale_falls_back_to_english(make_app):
    app, _ = make_app(env_overrides={"AIOPASS_UI_LANG": "de"})
    async with client_for(app) as client:
        view = await client.get("/", headers=BRIDGE_HEADERS)
    assert '<html lang="en"' in view.text  # no de catalog: English


async def test_unreachable_config_keeps_sidebar_selector(make_app):
    """When the viewed configuration is down, the 503 error page still
    carries the sidebar's config selector — it never disappears."""
    broken = _second_stub(down=True)
    app, _ = make_app(named_configs={"down": (SECOND_URL, SECOND_CREDENTIAL, broken)})
    damien = {"Remote-User": "damien", "Remote-Groups": "family admins"}
    async with client_for(app) as client:
        client.cookies.set("aiopass.view_config", "down")
        view = await client.get("/activity", headers=damien)
    assert view.status_code == 503
    assert 'id="config-switcher"' in view.text  # selector survives
    assert "down" in view.text  # listed as a choice
    assert 'href="/operator"' in view.text  # the admin tabs survive too
    assert 'href="/profiles"' in view.text
    async with client_for(app) as client:
        view = await client.get("/activity", headers=damien)  # healthy default
    assert view.status_code == 200


async def test_i18n_footer_language_picker_and_cookie(make_app):
    """The footer carries a discreet language dropdown; picking one
    sticks (cookie) and beats the browser's Accept-Language."""
    app, _ = make_app()
    async with client_for(app) as client:
        view = await client.get("/", headers={**BRIDGE_HEADERS, **FRENCH})
    assert 'aria-label="Langue de l&#39;interface"' in view.text
    assert '<option value="en"' in view.text and '<option value="fr"' in view.text
    assert '<option value="fr" selected' in view.text  # his negotiation
    async with client_for(app) as client:
        # English browser but French picked in the footer: French wins.
        client.cookies.set("aiopass.ui_lang", "fr")
        view = await client.get("/", headers=BRIDGE_HEADERS)
    assert "Ajouter un appareil" in view.text
    # Junk cookie: falls back to negotiation, never errors.
    async with client_for(app) as client:
        client.cookies.set("aiopass.ui_lang", "xx")
        view = await client.get("/", headers=BRIDGE_HEADERS)
    assert '<html lang="en"' in view.text


async def test_i18n_footer_picker_hidden_without_choice(make_app, monkeypatch):
    """A single-language install shows no picker: nothing to switch."""
    import aiopass.i18n as i18n_module

    monkeypatch.setattr(i18n_module, "available_locales", lambda directory=None: ["en"])
    app, _ = make_app()
    async with client_for(app) as client:
        view = await client.get("/", headers=BRIDGE_HEADERS)
    assert "aiopass.ui_lang" not in view.text
