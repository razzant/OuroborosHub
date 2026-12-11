"""The tool context of the work that owns a call, for tests that drive the manager directly.

``phone_hangup`` and ``phone_send_dtmf`` act only on the physical call their handle names, and only for the
context the plugin derived from the host's task record (``proof``): the task that placed the call, the owner's live
call it joined, or the voice turn running on the call the place opened. These helpers stand for that context."""
from typing import Any, Dict

TASK = "task-1"


def proof_for(call: Any) -> Dict[str, str]:
    owner = call.mode == "owner_call"
    return {"task_id": call.task_id, "owner_call_id": call.live_call_id if owner else "",
            "voice_call_id": "" if owner else call.call_id}


def hangup_own(manager: Any, reason: str = "agent_hangup"):
    """The current call's owner hangs it up (a coroutine). No current call: a request naming nothing."""
    call = manager.active
    if call is None:
        return manager.hangup("", "", "", proof={}, reason=reason)
    return manager.hangup(**call.handle(), proof=proof_for(call), reason=reason)


def dtmf_own(manager: Any, digits: str):
    call = manager.active
    if call is None:
        return manager.dtmf(digits, "", "", "", proof={})
    return manager.dtmf(digits, **call.handle(), proof=proof_for(call))
