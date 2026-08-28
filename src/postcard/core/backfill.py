"""Deciding what the local mirror fetches next.

Pure policy, and deliberately nothing else: no GTK, no sockets, no database.
The window owns the connections and the rows, mail_sync owns the round trips;
this owns the two questions actually worth arguing about -- which folder to
fill in next, and which of its messages -- so both can be tested without a
display or a server.

The mirror's unit of truth is the UID set. One `UID SEARCH ALL` per folder says
what the server holds; subtracting what is stored says what is still owed, and
the reverse says what has been deleted. Nothing here tracks a position, an
offset or a cursor, so nothing here can be left stale by a restart, a message
arriving mid-backfill, or an expunge renumbering the mailbox underneath it.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .models.folder import UNKNOWN_TOTAL, FolderRole

# The order roles get filled in. Mail the user is most likely to go looking for
# first, so that a mirror still filling is useful long before it is finished;
# STARRED is absent because every server that has one lists the same messages
# again under their real mailbox, and OTHER catches everything unlisted.
_ROLE_ORDER: tuple[FolderRole, ...] = (
    FolderRole.INBOX,
    FolderRole.SENT,
    FolderRole.ARCHIVE,
    FolderRole.DRAFTS,
    FolderRole.JUNK,
    FolderRole.TRASH,
)
_ROLE_RANK = {role: rank for rank, role in enumerate(_ROLE_ORDER)}


@dataclass(frozen=True, slots=True)
class FolderState:
    """One folder's standing in the mirror, as the scheduler sees it.

    A snapshot taken on the main thread and handed over, never a live Folder:
    the scheduler runs while the database is being written to, and every field
    here is one the write would change.

    The two counts carry defaults because scheduling and reporting want
    different halves of this. next_folder reads only the first five; progress
    reads only the last two. Counting the rows of every folder on every step,
    to fill a field the step will not look at, costs more than the fetch it is
    deciding -- so a caller that is only scheduling leaves them out.
    """

    folder_id: int
    account_id: int
    name: str
    role: FolderRole
    is_backfilled: bool
    local_count: int = 0
    server_total: int = UNKNOWN_TOTAL


@dataclass(frozen=True, slots=True)
class Progress:
    """How much of a folder is stored, out of what the server says it holds."""

    done: int
    total: int

    @property
    def is_complete(self) -> bool:
        return self.done >= self.total


def next_batch(
    server_uids: Iterable[str], local_uids: Iterable[str], size: int
) -> list[str]:
    """The next UIDs to fetch: the newest ones the server has and we don't.

    Newest first, because that is the direction the user reads and scrolls --
    the gap between what is on screen and what is stored closes from the top,
    so scrolling back meets fetched mail rather than a hole.

    Sorted numerically rather than lexically. UIDs arrive as strings and "9"
    sorts after "10" as text while being older as a UID, which would hand back
    a batch from the middle of the mailbox and call it the newest.
    """
    missing = set(server_uids) - set(local_uids)
    return sorted(missing, key=int, reverse=True)[:size]


def next_folder(
    states: Sequence[FolderState], in_view_ids: Iterable[int] = ()
) -> FolderState | None:
    """The folder to fill next, or None when every one of them is done.

    Whatever the user is looking at wins outright: clicking a folder must not
    put them behind a queue of fifty-eight others. Beyond that it is role
    order, then folder id, so the sequence is stable across restarts instead of
    depending on dictionary order.
    """
    priority = set(in_view_ids)
    candidates = [state for state in states if not state.is_backfilled]
    if not candidates:
        return None
    return min(candidates, key=lambda state: _rank(state, priority))


def _rank(state: FolderState, in_view_ids: set[int]) -> tuple[int, int, int]:
    return (
        0 if state.folder_id in in_view_ids else 1,
        _ROLE_RANK.get(state.role, len(_ROLE_ORDER)),
        state.folder_id,
    )


def progress(state: FolderState) -> Progress | None:
    """How far the mirror has got in one folder, or None if it can't say yet.

    None rather than a zero denominator: a folder nobody has inventoried has no
    honest number to show, and "0 of 0" reads as an empty folder rather than an
    unknown one.

    done is clamped to the total because the two are counted from different
    places. A message saved locally before the server has confirmed it -- a
    Sent copy, an Outbox draft -- is stored without ever being in a UID
    inventory, and "51 of 50" is a worse answer than a completed bar.
    """
    if state.server_total == UNKNOWN_TOTAL:
        return None
    return Progress(min(state.local_count, state.server_total), state.server_total)


def combined_progress(states: Iterable[FolderState]) -> Progress | None:
    """One folder's progress, or several summed -- for the unified inbox.

    Folders with nothing to report are left out rather than counted as zero, so
    one uninventoried mailbox cannot drag the total to look further behind than
    it is. If none of them can report, neither can this.
    """
    parts = [found for found in map(progress, states) if found is not None]
    if not parts:
        return None
    return Progress(
        done=sum(part.done for part in parts),
        total=sum(part.total for part in parts),
    )
