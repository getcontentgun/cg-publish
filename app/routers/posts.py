import re
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from app.auth import CurrentTenant
from app.errors import ApiError
from app.posts import MAX_MEDIA, MAX_TEXT_CHARS, Posts
from app.scheduler import Scheduler
from app.store import Post, Store
from app.times import Moment, timestamp

router = APIRouter()

ENCODED_PLUS = re.compile(r" (?=\d\d:?\d\d$)")

Text = Annotated[str, Field(min_length=1, max_length=MAX_TEXT_CHARS)]
Channels = Annotated[list[Literal["instagram", "facebook"]], Field(min_length=1)]
Media = Annotated[list[str], Field(min_length=1, max_length=MAX_MEDIA)]
Status = Literal["scheduled", "publishing", "published", "failed", "unknown", "cancelled"]


def _with_plus(value: object) -> object:
    # A + that a client did not encode arrives as a space.
    return ENCODED_PLUS.sub("+", value) if isinstance(value, str) else value


QueryMoment = Annotated[Moment | None, BeforeValidator(_with_plus)]


class Draft(BaseModel):
    # Without a time a post is published at once, so a misspelled publish_at must not be ignored.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: Text
    channels: Channels
    media: Media
    # Not optional: null would leave open whether "at once" is meant.
    publish_at: Moment = None


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: Text = None
    channels: Channels = None
    media: Media = None
    publish_at: Moment = None


def _public(post: Post) -> dict[str, Any]:
    return {
        "id": post.id,
        "text": post.text,
        "publish_at": timestamp(post.publish_at),
        "media": [medium.url for medium in post.media],
        "targets": [
            {
                "channel": target.channel,
                "status": target.status,
                "published_at": timestamp(target.published_at),
                "published_id": target.published_id,
                "permalink": target.permalink,
                "error": target.error,
            }
            for target in post.targets
        ],
        "created_at": timestamp(post.created_at),
        "updated_at": timestamp(post.updated_at),
    }


def _taken(request: Request, tenant: str, post: Post) -> dict[str, Any]:
    """The answer about a post that may be due by now: the scheduler takes it at once instead of
    at its next look."""
    scheduler: Scheduler = request.app.state.scheduler
    scheduler.tick()
    posts: Posts = request.app.state.posts
    return {"ok": True, "post": _public(posts.get(tenant, post.id))}


@router.post("/v1/posts", status_code=201)
async def create_post(request: Request, tenant: CurrentTenant, draft: Draft) -> dict:
    posts: Posts = request.app.state.posts
    post = await posts.create(
        tenant.name,
        text=draft.text,
        channels=draft.channels,
        media=draft.media,
        publish_at=draft.publish_at,
    )
    return _taken(request, tenant.name, post)


@router.get("/v1/posts")
async def list_posts(
    request: Request,
    tenant: CurrentTenant,
    since: Annotated[QueryMoment, Query(alias="from")] = None,
    until: Annotated[QueryMoment, Query(alias="to")] = None,
    status: Status | None = None,
) -> dict:
    store: Store = request.app.state.store
    posts = store.posts(tenant.name, since=since, until=until, status=status)
    return {"ok": True, "posts": [_public(post) for post in posts]}


@router.get("/v1/posts/{post_id}")
async def get_post(request: Request, post_id: str, tenant: CurrentTenant) -> dict:
    posts: Posts = request.app.state.posts
    return {"ok": True, "post": _public(posts.get(tenant.name, post_id))}


@router.patch("/v1/posts/{post_id}")
async def change_post(
    request: Request, post_id: str, tenant: CurrentTenant, change: Change
) -> dict:
    given = change.model_dump(include=change.model_fields_set)
    if not given:
        raise ApiError(400, "Give at least one of text, channels, media and publish_at.")
    posts: Posts = request.app.state.posts
    post = await posts.change(tenant.name, post_id, **given)
    return _taken(request, tenant.name, post)


@router.delete("/v1/posts/{post_id}")
async def cancel_post(request: Request, post_id: str, tenant: CurrentTenant) -> dict:
    posts: Posts = request.app.state.posts
    return {"ok": True, "post": _public(posts.cancel(tenant.name, post_id))}
