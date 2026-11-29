# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""App sign-in's consent API: what the consent page reads and the person's answer.

Session JWTs only, as connecting an app creates a way in: a personal access token gets 403, and REST refuses MCP-only
tokens anyway. The consent cookie the authorize endpoint set must come with each call, so a consent link forwarded to
someone else's browser is refused. While app sign-in is off, both answer 404.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Path, Request, Response

from api.core.auth import CurrentUserDep
from api.models.oauth import ConsentDecision, ConsentRedirect, ConsentView
from api.oauth.consent import CONSENT_COOKIE, CONSENT_COOKIE_PATH
from api.routes.common import consent_service_of

router = APIRouter(prefix="/oauth")

RequestId = Annotated[str, Path(min_length=1, max_length=128)]


@router.get("/requests/{request_id}", response_model=ConsentView)
async def read_sign_in(
    request: Request, request_id: RequestId, user: CurrentUserDep
) -> ConsentView:
    """A waiting app sign-in as the consent page shows it to the signed-in person."""
    user.require_session("connect an app")
    return await consent_service_of(request).view(
        request_id, request.cookies.get(CONSENT_COOKIE), user.id
    )


@router.post("/requests/{request_id}/decision", response_model=ConsentRedirect)
async def decide_sign_in(
    request: Request,
    response: Response,
    request_id: RequestId,
    decision: ConsentDecision,
    user: CurrentUserDep,
) -> ConsentRedirect:
    """The person's answer, once: where the browser goes next, back to the app."""
    user.require_session("connect an app")
    redirect = await consent_service_of(request).decide(
        request_id, request.cookies.get(CONSENT_COOKIE), decision, user.id
    )
    response.delete_cookie(CONSENT_COOKIE, path=CONSENT_COOKIE_PATH)
    return redirect
