from enum import StrEnum

from gi.repository import GObject

# server_total before the folder's first inventory. Not 0: a folder nobody has
# looked at yet and one the server says is empty need to stay distinguishable.
UNKNOWN_TOTAL = -1


class FolderRole(StrEnum):
    """What a mailbox is for, inferred from its name by role_for_folder.

    A StrEnum so it compares and persists as the plain lowercase string it
    always was -- the database column and the icon table are unchanged.

    Here rather than beside role_for_folder, which classifies names and stays
    in mail_sync: core.backfill orders folders by role, and core cannot import
    upwards. Same reason MessageHeader lives here -- mail_sync re-exports both.
    """

    INBOX = "inbox"
    SENT = "sent"
    DRAFTS = "drafts"
    TRASH = "trash"
    JUNK = "junk"
    ARCHIVE = "archive"
    STARRED = "starred"
    OTHER = "other"


class Folder(GObject.Object):
    __gtype_name__ = "PostcardFolder"

    def __init__(
        self,
        *,
        id: int,
        account_id: int,
        name: str,
        icon_name: str,
        parent_id: int | None = None,
        delimiter: str = "/",
        uid_validity: str = "",
        is_backfilled: bool = False,
        server_total: int = UNKNOWN_TOTAL,
    ) -> None:
        super().__init__()
        self.id: int = id
        self.account_id: int = account_id
        self.name: str = name
        self.icon_name: str = icon_name
        self.parent_id: int | None = parent_id
        self.delimiter: str = delimiter
        # The last three are the mirror's bookkeeping: which incarnation of the
        # mailbox the stored UIDs belong to, whether every message in it has
        # been fetched, and how many the server says there are.
        self.uid_validity: str = uid_validity
        self.is_backfilled: bool = is_backfilled
        self.server_total: int = server_total

    # Strip to the leaf name only when there is a parent row to indent under.
    @property
    def display_delimiter(self) -> str | None:
        return self.delimiter if self.parent_id is not None else None
