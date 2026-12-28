import asyncio
import logging
from dataclasses import asdict
from typing import Any

from app.accounts import Account, Accounts, NotPossible
from app.channel import PUBLIC, ChannelError, Numbers
from app.crypto import SealError
from app.store import PUBLISHED, TIKTOK, YOUTUBE, Claim, Post, Store, Target, platform

logger = logging.getLogger(__name__)

# The remote MCP server waits 30 seconds for the answer.
TIMEOUT_S = 20.0
# YouTube always tells the id of a video, but app/consents.py does not keep it for ever.
NO_VIDEO = (
    "The video is not on YouTube any more, or the channel was disconnected since, so there are no "
    "numbers."
)


async def numbers_of(
    post: Post, accounts: Accounts, store: Store, now: int
) -> list[dict[str, Any]]:
    """What the platforms count for a post, for every channel it is out on. A channel that fails
    says why and does not stop the others."""
    out = [target for target in post.targets if target.status == PUBLISHED]
    return await asyncio.gather(*(_of_target(post, target, accounts, store, now) for target in out))


async def _of_target(
    post: Post, target: Target, accounts: Accounts, store: Store, now: int
) -> dict[str, Any]:
    numbers, reason = Numbers(), None
    try:
        if target.published_id is None and target.channel == YOUTUBE:
            raise NotPossible(NO_VIDEO)
        if target.published_id is None and target.channel != TIKTOK:
            raise NotPossible(
                f"{platform(target.channel)} did not tell the id of the post, so its numbers stay "
                "unknown."
            )
        async with asyncio.timeout(TIMEOUT_S):
            account = await accounts.open(post.tenant, target.channel)
            published_id = target.published_id
            if published_id is None:
                published_id = await _late_id(Claim(post, target.channel), account, store, now)
            numbers = await account.numbers(published_id)
    except TimeoutError:
        reason = f"{platform(target.channel)} did not answer in time."
    except (NotPossible, SealError, ChannelError) as error:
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


async def _late_id(claim: Claim, account: Account, store: Store, now: int) -> str:
    """The id of a post on TikTok that was not known yet when it went out. It is stored with the
    address of the post."""
    if claim.post.tiktok.privacy != PUBLIC:
        raise NotPossible("TikTok tells numbers of public posts only.")
    published_id = await account.post_id(claim.target.container_id)
    if published_id is None:
        raise NotPossible("TikTok does not tell the id of the post yet, so there are no numbers.")
    permalink = await account.permalink(published_id)
    store.update_target(claim, now, published_id=published_id, permalink=permalink)
    return published_id
