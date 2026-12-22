"""GET /api/v1/mba/admin/me: every capability a role can hold must be allowed by the response model.

Regression: adding the `growth` capability made /admin/me fail with a 500 for super admins, because the
AdminMe response model still listed only the four older capabilities.
"""

from __future__ import annotations

import typing

import pytest

from api.auth import CurrentAdmin, require_admin
from api.main import app
from api.mba import admin_roles
from api.mba.authoring import AdminMe

ME = "/api/v1/mba/admin/me"


def test_response_model_allows_every_capability():
    (item,) = typing.get_args(AdminMe.model_fields["capabilities"].annotation)
    assert set(typing.get_args(item)) == set(admin_roles.CAPABILITIES)


@pytest.mark.parametrize("role", ["superAdmin", "marketing", "mbaFaculty", "COURSE", "mbaAnalyst", "marketingIntern",
                                  "mbaModerator", "mbaCommunityReader"])
def test_me_answers_for_every_role(api, role):
    app.dependency_overrides[require_admin] = lambda: CurrentAdmin(admin_id="a@pc.in", email="a@pc.in", role=role)
    res = api.get(ME)
    assert res.status_code == 200, res.text
    assert res.json()["capabilities"] == admin_roles.capabilities_of(role)


def test_super_admin_has_growth(api):
    app.dependency_overrides[require_admin] = lambda: CurrentAdmin(admin_id="b@pc.in", email="b@pc.in", role="superAdmin")
    assert "growth" in api.get(ME).json()["capabilities"]


def test_community_capabilities():
    """Regression guard for the AdminMe Literal: the moderation capabilities must round-trip through /admin/me."""
    assert admin_roles.capabilities_of("mbaModerator") == ["community"]
    assert admin_roles.capabilities_of("mbaCommunityReader") == ["communityRead"]
    assert {"community", "communityRead"} <= set(admin_roles.capabilities_of("superAdmin"))
    assert "community" not in admin_roles.capabilities_of("COURSE")  # least privilege, like growth


def test_me_lists_community_for_super_admin(api):
    app.dependency_overrides[require_admin] = lambda: CurrentAdmin(admin_id="b@pc.in", email="b@pc.in", role="superAdmin")
    res = api.get(ME)
    assert res.status_code == 200, res.text
    assert {"community", "communityRead"} <= set(res.json()["capabilities"])
