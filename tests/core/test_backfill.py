import pytest

from postcard.core.backfill import (
    FolderState,
    combined_progress,
    next_batch,
    next_folder,
    progress,
)
from postcard.core.models.folder import UNKNOWN_TOTAL, FolderRole


def state(folder_id: int = 1, **kwargs) -> FolderState:
    kwargs.setdefault("account_id", 1)
    kwargs.setdefault("name", f"folder-{folder_id}")
    kwargs.setdefault("role", FolderRole.OTHER)
    kwargs.setdefault("is_backfilled", False)
    kwargs.setdefault("local_count", 0)
    kwargs.setdefault("server_total", UNKNOWN_TOTAL)
    return FolderState(folder_id=folder_id, **kwargs)


# --- next_batch -------------------------------------------------------------


def test_the_next_batch_is_what_the_server_has_and_we_do_not():
    assert next_batch({"1", "2", "3"}, {"2"}, size=10) == ["3", "1"]


def test_the_next_batch_is_the_newest_missing_uids_first():
    assert next_batch({"1", "5", "9"}, set(), size=10) == ["9", "5", "1"]


def test_uids_are_ordered_as_numbers_not_as_text():
    # "9" sorts after "10" as text, which would call the older message newer.
    assert next_batch({"9", "10", "100"}, set(), size=2) == ["100", "10"]


def test_a_batch_is_capped_at_the_requested_size():
    assert next_batch({str(uid) for uid in range(1, 100)}, set(), size=3) == [
        "99",
        "98",
        "97",
    ]


def test_nothing_is_owed_once_every_server_uid_is_stored():
    assert next_batch({"1", "2"}, {"1", "2", "3"}, size=10) == []


def test_a_uid_we_hold_that_the_server_dropped_is_not_refetched():
    # The reverse subtraction is prune_stale_emails' business, not this one's.
    assert next_batch({"1"}, {"1", "7"}, size=10) == []


# --- next_folder ------------------------------------------------------------


def test_no_unfinished_folder_means_nothing_to_do():
    assert next_folder([state(1, is_backfilled=True)]) is None


def test_an_empty_folder_list_is_not_an_error():
    assert next_folder([]) is None


def test_a_finished_folder_is_skipped_for_an_unfinished_one():
    finished = state(1, role=FolderRole.INBOX, is_backfilled=True)
    pending = state(2, role=FolderRole.TRASH)

    assert next_folder([finished, pending]) is pending


def test_folders_are_filled_in_role_order():
    folders = [
        state(1, role=FolderRole.TRASH),
        state(2, role=FolderRole.SENT),
        state(3, role=FolderRole.INBOX),
    ]

    assert next_folder(folders).role is FolderRole.INBOX


def test_an_unclassified_folder_sorts_after_every_role():
    folders = [state(1, role=FolderRole.OTHER), state(2, role=FolderRole.TRASH)]

    assert next_folder(folders).role is FolderRole.TRASH


def test_the_folder_on_screen_wins_over_role_order():
    inbox = state(1, role=FolderRole.INBOX)
    watched = state(9, role=FolderRole.OTHER)

    assert next_folder([inbox, watched], in_view_ids=[9]) is watched


def test_a_folder_on_screen_that_is_already_finished_does_not_win():
    watched = state(9, role=FolderRole.OTHER, is_backfilled=True)
    inbox = state(1, role=FolderRole.INBOX)

    assert next_folder([watched, inbox], in_view_ids=[9]) is inbox


def test_folders_sharing_a_role_are_ordered_by_id_so_the_sequence_is_stable():
    folders = [state(7, role=FolderRole.OTHER), state(3, role=FolderRole.OTHER)]

    assert next_folder(folders).folder_id == 3
    assert next_folder(list(reversed(folders))).folder_id == 3


# --- progress ---------------------------------------------------------------


def test_a_folder_nobody_has_inventoried_reports_no_progress():
    assert progress(state(server_total=UNKNOWN_TOTAL)) is None


def test_progress_is_what_is_stored_out_of_what_the_server_holds():
    found = progress(state(local_count=30, server_total=100))

    assert (found.done, found.total) == (30, 100)
    assert found.is_complete is False


def test_a_fully_stored_folder_reads_as_complete():
    assert progress(state(local_count=100, server_total=100)).is_complete is True


def test_more_stored_than_the_server_lists_is_clamped_not_shown():
    # A Sent copy saved before the server confirmed it is stored without ever
    # having been in a UID inventory. "51 of 50" is the wrong thing to show.
    found = progress(state(local_count=51, server_total=50))

    assert (found.done, found.total) == (50, 50)
    assert found.is_complete is True


def test_an_empty_folder_is_complete_rather_than_unknown():
    assert progress(state(local_count=0, server_total=0)).is_complete is True


# --- combined_progress ------------------------------------------------------


def test_combined_progress_sums_the_folders_it_is_given():
    found = combined_progress(
        [
            state(1, local_count=10, server_total=100),
            state(2, local_count=5, server_total=50),
        ]
    )

    assert (found.done, found.total) == (15, 150)


def test_a_folder_with_nothing_to_report_is_left_out_of_the_sum():
    found = combined_progress(
        [
            state(1, local_count=10, server_total=100),
            state(2, server_total=UNKNOWN_TOTAL),
        ]
    )

    assert (found.done, found.total) == (10, 100)


@pytest.mark.parametrize("states", [[], [state(server_total=UNKNOWN_TOTAL)]])
def test_combined_progress_reports_nothing_when_no_folder_can(states):
    assert combined_progress(states) is None


def test_scheduling_does_not_depend_on_the_counts():
    # next_folder reads neither, so a caller that is only scheduling can leave
    # them out rather than counting the rows of every folder on every step.
    bare = FolderState(
        folder_id=1,
        account_id=1,
        name="INBOX",
        role=FolderRole.INBOX,
        is_backfilled=False,
    )
    counted = FolderState(
        folder_id=2,
        account_id=1,
        name="Archive",
        role=FolderRole.ARCHIVE,
        is_backfilled=False,
        local_count=9999,
        server_total=9999,
    )

    assert next_folder([counted, bare]) is bare
    assert progress(bare) is None
