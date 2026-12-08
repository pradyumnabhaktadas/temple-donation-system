"""Short-TTL in-process cache for read-only public lookup tables.

Every public donation page (/, /festival-seva, /bace-rent, /courses,
/dhoti-kurta-contribution, /pc/<slug>, /about) reads small lookup tables
(Campaign, LiveToGivePurpose, AssociatedWith, PreachingCenter, Festival,
SevaType, BaceProperty, Course) that rarely change.  On a single-worker
Render deployment talking to remote Postgres with ``pool_pre_ping=True``,
re-querying those 4-5 tables on every GET adds hundreds of milliseconds of
TTFB and queues visitors behind the sole worker.

Values are stored as lightweight immutable snapshots (not live SQLAlchemy
instances) so cached objects can never raise DetachedInstanceError across
requests, and SQLAlchemy session listeners automatically invalidate the
cache the moment any watched lookup model is inserted, updated, or deleted.
"""
from dataclasses import dataclass
import threading
import time

from sqlalchemy import event
from sqlalchemy.orm import Session


DEFAULT_TTL_SECONDS = 60.0
MAX_CACHE_ENTRIES = 128

_lock = threading.RLock()
_cache = {}  # key -> (expires_at_monotonic, value)
_listeners_registered = False
_watched_models = ()
_watched_table_names = frozenset()


@dataclass(frozen=True)
class CampaignSnap:
    id: int
    name: str
    is_80g: bool
    min_amount: float
    is_active: bool
    suppress_receipt: bool


@dataclass(frozen=True)
class PurposeSnap:
    id: int
    name: str
    is_80g: bool


@dataclass(frozen=True)
class OptionSnap:
    id: int
    name: str


@dataclass(frozen=True)
class PreachingCenterSnap:
    id: int
    name: str
    slug: str
    is_active: bool


@dataclass(frozen=True)
class FestivalSnap:
    id: int
    name: str
    event_date: object


@dataclass(frozen=True)
class PricedOptionSnap:
    id: int
    name: str
    suggested_amount: object


def snapshot_campaign(campaign):
    if campaign is None:
        return None
    return CampaignSnap(
        id=campaign.id,
        name=campaign.name,
        is_80g=bool(campaign.is_80g),
        min_amount=campaign.min_amount,
        is_active=bool(campaign.is_active),
        suppress_receipt=bool(campaign.suppress_receipt),
    )


def get_or_load(key, loader, ttl=DEFAULT_TTL_SECONDS, cache_none=True):
    """Return a cached value for ``key`` if still fresh, otherwise call ``loader()``."""
    now = time.monotonic()
    with _lock:
        entry = _cache.get(key)
        if entry is not None and entry[0] > now:
            return entry[1]

    value = loader()
    if value is None and not cache_none:
        return None
    expires_at = time.monotonic() + ttl
    with _lock:
        if len(_cache) >= MAX_CACHE_ENTRIES and key not in _cache:
            _cache.clear()
        _cache[key] = (expires_at, value)
    return value


def invalidate_all():
    """Drop all cached public lookup entries."""
    with _lock:
        _cache.clear()


def _session_touched_watched_model(session):
    if not _watched_models:
        return False
    for obj in (*session.new, *session.dirty, *session.deleted):
        if isinstance(obj, _watched_models):
            return True
    return False


def _on_before_flush(session, _flush_context, _instances):
    if _session_touched_watched_model(session):
        session.info["_invalidate_public_cache"] = True


def _on_after_flush(session, _flush_context):
    if session.info.get("_invalidate_public_cache"):
        invalidate_all()


def _on_do_orm_execute(orm_execute_state):
    if not (orm_execute_state.is_update or orm_execute_state.is_delete):
        return
    if not _watched_table_names:
        return
    try:
        table = orm_execute_state.statement.table
        table_name = getattr(table, "name", None)
    except AttributeError:
        table_name = None
    if table_name in _watched_table_names or table_name is None:
        orm_execute_state.session.info["_invalidate_public_cache"] = True
        invalidate_all()


def _on_after_commit(session):
    if session.info.pop("_invalidate_public_cache", False):
        invalidate_all()


def _on_after_rollback(session):
    if session.info.pop("_invalidate_public_cache", False):
        invalidate_all()


def register_invalidation_listeners(watched_models):
    """Attach SQLAlchemy Session listeners once so mutations auto-clear the cache."""
    global _listeners_registered, _watched_models, _watched_table_names
    with _lock:
        _watched_models = tuple(watched_models)
        _watched_table_names = frozenset(
            m.__tablename__ for m in _watched_models if hasattr(m, "__tablename__")
        )
        if _listeners_registered:
            return
        event.listen(Session, "before_flush", _on_before_flush)
        event.listen(Session, "after_flush", _on_after_flush)
        event.listen(Session, "do_orm_execute", _on_do_orm_execute)
        event.listen(Session, "after_commit", _on_after_commit)
        event.listen(Session, "after_rollback", _on_after_rollback)
        _listeners_registered = True
