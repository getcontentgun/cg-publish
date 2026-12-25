import asyncio
import logging
from dataclasses import asdict
from typing import Any

from app import meta
from app.accounts import Accounts, NotPossible
from app.crypto import SealError
from app.store import PUBLISHED, Post, Target

logger = logging.getLogger(__name__)

# The remote MCP server waits 30 seconds for the answer.
TIMEOUT_S = 20.0


async def numbers_of(post: Post, accounts: Accounts) -> list[dict[str, Any]]:
    """What Meta counts for a post, for every channel it is out on. A channel that fails says why
    and does not stop the other."""
    out = [target for target in post.targets if target.status == PUBLISHED]
    return await asyncio.gather(*(_of_target(post, target, accounts) for target in out))


async def _of_target(post: Post, target: Target, accounts: Accounts) -> dict[str, Any]:
    numbers, reason = meta.Numbers(), None
    try:
        if target.published_id is None:
            raise NotPossible("Meta did not tell the id of the post, so its numbers stay unknown.")
        async with asyncio.timeout(TIMEOUT_S):
            account = await accounts.open(post.tenant, target.channel)
            numbers = await account.numbers(target.published_id)
    except TimeoutError:
        reason = "Meta did not answer in time."
    except (NotPossible, SealError, meta.GraphError) as error:
        reason = str(error)
    if reason is not None:
        logger.info(
            "No numbers for tenant=%s channel=%s post=%s: %s",
            post.tenant,
            target.channel,
            post.id,
            reason,
        )
    return {"channel": target.channel, **asdict(numbers), "error": reason}
