import os, secrets, time
from typing import Annotated, Any, Dict, Optional
from fastapi import Header, HTTPException


def mount(app, *, get_conn, api_token, extract_bearer, require_admin78) -> None:
    @app.post("/v1/admin/code-changed")
    def admin_code_changed(authorization: Annotated[Optional[str], Header()] = None):
        """Nudge every cart to check for a new Shorebird patch (payload-free FCM).
        Auth: admin78 session, shared API_TOKEN, or CODE_PUSH_TOKEN (CI)."""
        token = extract_bearer(authorization)
        ci = os.environ.get("CODE_PUSH_TOKEN")
        if token == api_token or (ci and token and secrets.compare_digest(token.encode(), ci.encode())):
            caller = {"username": "ci"}
        else:
            caller = require_admin78(authorization)
        from fcm import _fanout, FcmError
        try:
            return _fanout(get_conn, f"code:{caller.get('username', '?')}", None,
                           {"action": "code-changed", "ts": str(int(time.time()))})
        except FcmError as e:
            raise HTTPException(500, f"FCM send failed: {e}")




def broadcast_code_changed(get_conn, triggered_by: str) -> Dict[str, Any]:
    """Nudge every registered cart to check for a new Shorebird code patch right now.
    Payload-free doorbell: the app decides what to do. Missed pushes self-heal on the
    app's next scheduled check."""
    from fcm import _fanout
    data = {"action": "code-changed", "ts": str(int(time.time()))}
    return _fanout(get_conn, triggered_by, None, data)