"""YouTube's rules for what the service stores of it: read that anew within 30 days, find out in the
same time whether the owner still agrees, and delete what does not pass. So the service asks about
every connected channel once a day."""

import logging
from collections.abc import Sequence

from app.accounts import Accounts, NotPossible
from app.channel import ChannelError, NoAccount
from app.crypto import SealError
from app.store import YOUTUBE, Claim, Grant, Store
from app.times import DAY_S, Clock
from app.youtube import ConsentEnded

logger = logging.getLogger(__name__)


class Consents:
    """Keeps what is stored of YouTube up to date, and changes nothing there. A channel whose
    consent has ended is stored for some more days, with the ids of its videos: whoever connects it
    again by then keeps the addresses and the numbers of its posts."""

    def __init__(self, store: Store, accounts: Accounts, clock: Clock):
        self._store = store
        self._accounts = accounts
        self._clock = clock

    def _now(self) -> int:
        return int(self._clock())

    async def look_after(self) -> None:
        """Deletes what may not be kept any longer, then asks about every channel that is due."""
        for grant in self._store.lapsed(self._now()):
            self._store.withdraw(grant.tenant, grant.channel)
            logger.info(
                "Deleted the account of tenant=%s channel=%s, whose consent has ended",
                grant.tenant,
                grant.channel,
            )
        orphaned = self._store.orphaned(YOUTUBE)
        if orphaned:
            self._forget(orphaned)
            logger.info("Forgot %d videos of channels that are disconnected", len(orphaned))
        while due := self._store.unchecked(YOUTUBE, self._now() - DAY_S):
            # Before the first request, so that a failure and another run find it done for today.
            self._store.update_grant(due[0], checked_at=self._now())
            await self._check(due[0])

    async def _check(self, grant: Grant) -> None:
        about = grant.tenant, grant.channel
        try:
            account = await self._accounts.reach(*about, grant.account_id)
            account_id, name = await account.channel()
            claims = self._store.identified(*about)
            existing = await account.existing([claim.target.container_id for claim in claims])
        except (ConsentEnded, NoAccount) as error:
            if grant.ended_at is None and self._store.update_grant(
                grant, ended_at=self._now(), reminded_at=None
            ):
                logger.warning("Not connected tenant=%s channel=%s: %s", *about, error.message)
            return
        except (NotPossible, SealError, ChannelError) as error:
            logger.warning("Not checked tenant=%s channel=%s: %s", *about, error)
            return
        gone = [claim for claim in claims if claim.target.container_id not in existing]
        self._forget(gone)
        values = {"account_id": account_id, "name": name}
        if grant.ended_at is not None:
            values |= {"ended_at": None, "reminded_at": None}
        self._store.update_grant(grant, **values)
        logger.info(
            "Checked tenant=%s channel=%s: %d videos, %d of them gone",
            *about,
            len(claims),
            len(gone),
        )

    def _forget(self, claims: Sequence[Claim]) -> None:
        """Deletes all that names the videos of these targets."""
        for claim in claims:
            self._store.update_target(
                claim, self._now(), container_id=None, published_id=None, permalink=None
            )
