import asyncio
import logging

import httpx

from common.schemas.assignments import WorkAssignment
from worker.config import WorkerSettings
from worker.preemption.control import ControlStore


class ClaimFailed(RuntimeError):
    pass


class ClaimRejected(ClaimFailed):
    """The controller rejected authentication or the worker protocol."""


async def claim_once(settings: WorkerSettings, *, single_attempt: bool = False) -> WorkAssignment | None:
    """Make one explicit claim; this function never launches or retries an assignment."""
    store = ControlStore(settings)
    if not store.read().accepts_work:
        logging.getLogger(__name__).debug('Local participation/contribution blocks claim; no controller request sent')
        return None
    from worker.agent.reconciliation import reconcile, ReconciliationFailed, ReconciliationRejected
    try:
        if not await reconcile(settings):
            raise ClaimFailed('Existing execution/reservation unresolved; no new claim made')
    except ReconciliationRejected as exc:
        raise ClaimRejected(str(exc)) from None
    except ReconciliationFailed as exc:
        raise ClaimFailed(str(exc)) from None
    # Reconciliation can wait on engine/controller I/O. Provider intent changed
    # during that wait takes precedence over the earlier participation snapshot.
    state = store.read()
    if not state.accepts_work:
        return None
    try:
        async with httpx.AsyncClient(
            base_url=str(settings.controller_url).rstrip("/") + "/",
            headers={"Authorization": f"Bearer {settings.token.get_secret_value()}"},
            timeout=5, trust_env=False, follow_redirects=False,
        ) as client:
            sent = asyncio.get_running_loop().time()
            request = {'json': {'single_attempt': True}} if single_attempt else {}
            response = await client.post(f"v1/workers/{settings.id}/claim", **request)
            response.raise_for_status()
            if response.status_code == 204:
                return None
            assignment = WorkAssignment.model_validate(response.json())
            assignment._provider_stop_sequence = state.stop_sequence
            assignment._lease_deadline = sent + assignment.lease_duration_seconds
            return assignment
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in (408, 429) or status >= 500:
            raise ClaimFailed(f"Claim response HTTP {status}; assignment may have committed") from None
        raise ClaimRejected(f"Claim rejected (HTTP {status}); check worker credentials and controller") from None
    except httpx.RequestError:
        raise ClaimFailed("Claim response unavailable; assignment may have committed. Inspect controller state before another claim") from None
    except ValueError:
        raise ClaimFailed("Invalid claim response; inspect controller state before another claim") from None
