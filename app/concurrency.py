import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import TypeVar

Item = TypeVar("Item")
Result = TypeVar("Result")


async def each(
    items: Sequence[Item], make: Callable[[int, Item], Awaitable[Result]], limit: int
) -> list[Result]:
    """What make() returns for the number and the value of every item, in their order, limit at a
    time. The first failure stops the others."""
    slots = asyncio.Semaphore(limit)

    async def one(number: int, item: Item) -> Result:
        async with slots:
            return await make(number, item)

    try:
        async with asyncio.TaskGroup() as group:
            tasks = [
                group.create_task(one(number, item)) for number, item in enumerate(items, start=1)
            ]
    except ExceptionGroup as failures:
        raise failures.exceptions[0] from None
    return [task.result() for task in tasks]
