import re
from dataclasses import asdict
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field
from pydantic_core import PydanticCustomError

from app.auth import CurrentTenant
from app.errors import ApiError
from app.insights import numbers_of
from app.posts import (
    MAX_ALT_TEXT_CHARS,
    MAX_COLLABORATORS,
    MAX_COMMENT_CHARS,
    MAX_MEDIA,
    MAX_TEXT_CHARS,
    Posts,
)
from app.scheduler import Scheduler
from app.store import Post, Store
from app.times import Moment, timestamp

router = APIRouter()

ENCODED_PLUS = re.compile(r" (?=\d\d:?\d\d$)")
USERNAME = re.compile(r"[A-Za-z0-9._]{1,30}")
PLACE_ID = re.compile(r"[0-9]*")


def _username(value: str) -> str:
    name = value.removeprefix("@")
    if not USERNAME.fullmatch(name):
        raise PydanticCustomError("username", "must be the user name of an Instagram account")
    return name


def _place_id(value: str) -> str:
    if not PLACE_ID.fullmatch(value):
        raise PydanticCustomError("place", "must be the number of a Facebook page with an address")
    return value


Text = Annotated[str, Field(min_length=1, max_length=MAX_TEXT_CHARS)]
Channels = Annotated[
    list[Literal["instagram", "facebook", "tiktok", "youtube", "linkedin"]], Field(min_length=1)
]
Media = Annotated[list[str], Field(min_length=1, max_length=MAX_MEDIA)]
AltText = Annotated[str, Field(max_length=MAX_ALT_TEXT_CHARS)]
Collaborators = Annotated[
    list[Annotated[str, AfterValidator(_username)]], Field(max_length=MAX_COLLABORATORS)
]
PlaceId = Annotated[str, AfterValidator(_place_id)]
Comment = Annotated[str, Field(max_length=MAX_COMMENT_CHARS)]
Status = Literal["scheduled", "publishing", "published", "failed", "unknown", "cancelled"]


def _with_plus(value: object) -> object:
    # A + that a client did not encode arrives as a space.
    return ENCODED_PLUS.sub("+", value) if isinstance(value, str) else value


QueryMoment = Annotated[Moment | None, BeforeValidator(_with_plus)]


class TikTok(BaseModel):
    model_config = ConfigDict(extra="forbid")

    privacy: Literal["public", "friends", "followers", "private"] = "public"
    comments: bool = True
    duet: bool = True
    stitch: bool = True
    own_brand: bool = False
    paid_partnership: bool = False
    cover_at: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = None


class YouTube(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = ""
    privacy: Literal["public", "unlisted", "private"] = "public"
    made_for_kids: bool = False


class Draft(BaseModel):
    # Without a time a post is published at once, so a misspelled publish_at must not be ignored.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: Text
    channels: Channels
    media: Media
    cover: str = ""
    alt_texts: list[AltText] = []
    ai_generated: bool = False
    collaborators: Collaborators = []
    place_id: PlaceId = ""
    first_comment: Comment = ""
    tiktok: TikTok = None
    youtube: YouTube = None
    # Not optional: null would leave open whether "at once" is meant.
    publish_at: Moment = None


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: Text = None
    channels: Channels = None
    media: Media = None
    cover: str = None
    alt_texts: list[AltText] = None
    ai_generated: bool = None
    collaborators: Collaborators = None
    place_id: PlaceId = None
    first_comment: Comment = None
    tiktok: TikTok = None
    youtube: YouTube = None
    publish_at: Moment = None


def _part(status: str | None, error: str | None) -> dict[str, Any] | None:
    return None if status is None else {"status": status, "error": error}


def _public(post: Post) -> dict[str, Any]:
    return {
        "id": post.id,
        "text": post.text,
        "publish_at": timestamp(post.publish_at),
        "media": [medium.url for medium in post.media],
        "cover": "" if post.cover is None else post.cover.url,
        "alt_texts": [medium.alt_text for medium in post.media],
        "ai_generated": post.ai_generated,
        "collaborators": post.collaborators,
        "place_id": post.place_id,
        "first_comment": post.first_comment,
        "tiktok": None if post.tiktok is None else asdict(post.tiktok),
        "youtube": None if post.youtube is None else asdict(post.youtube),
        "targets": [
            {
                "channel": target.channel,
                "status": target.status,
                "published_at": timestamp(target.published_at),
                "published_id": target.published_id,
                "permalink": target.permalink,
                "error": target.error,
                "ai_label": _part(target.label_status, target.label_error),
                "cover": _part(target.cover_status, target.cover_error),
                "comment": _part(target.comment_status, target.comment_error),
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
    post = await posts.create(tenant.name, **draft.model_dump())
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


@router.get("/v1/posts/{post_id}/insights")
async def get_insights(request: Request, post_id: str, tenant: CurrentTenant) -> dict:
    state = request.app.state
    posts: Posts = state.posts
    post = posts.get(tenant.name, post_id)
    targets = await numbers_of(post, state.accounts, state.store, int(state.clock()))
    return {"ok": True, "insights": {"id": post.id, "targets": targets}}


@router.patch("/v1/posts/{post_id}")
async def change_post(
    request: Request, post_id: str, tenant: CurrentTenant, change: Change
) -> dict:
    given = change.model_dump(include=change.model_fields_set)
    if not given:
        raise ApiError(400, f"Give at least one of {', '.join(Change.model_fields)}.")
    posts: Posts = request.app.state.posts
    post = await posts.change(tenant.name, post_id, **given)
    return _taken(request, tenant.name, post)


@router.delete("/v1/posts/{post_id}")
async def cancel_post(request: Request, post_id: str, tenant: CurrentTenant) -> dict:
    posts: Posts = request.app.state.posts
    return {"ok": True, "post": _public(posts.cancel(tenant.name, post_id))}
