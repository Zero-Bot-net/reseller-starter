"""Game-panel sign-in through /sso/panel."""

import logging
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, RedirectResponse

import zb
from starter import auth

router = APIRouter()
log = logging.getLogger("starter")


@router.get("/sso/panel")
def sso_panel(request: Request, state: str = "", panel: str = ""):
    """The game panel sends a signed-out customer here (set this site as
    "Your own billing site" in the Zero-Bot dashboard). Once we know who they
    are, Zero-Bot gives a one-use address that signs them in there."""
    if not state:
        return PlainTextResponse("Missing state.", status_code=400)
    user, _ = auth.current_user(request)
    if not user:
        back = "/sso/panel?" + urlencode({"state": state, "panel": panel})
        return RedirectResponse("/login?" + urlencode({"next": back}), status_code=303)
    try:
        data, _ = zb.call("POST", f"/customers/{user['zb_customer_id']}/panel-sso", {"state": state, "panel": panel})
    except zb.ZBError as e:
        log.warning("panel-sso for user %s: %s", user["id"], e)
        return PlainTextResponse(f"Could not sign you in to the panel: {e.message}", status_code=502)
    url = data.get("url", "")
    if urlparse(url).scheme != "https":
        return PlainTextResponse("Could not sign you in to the panel.", status_code=502)
    return RedirectResponse(url, status_code=303)
