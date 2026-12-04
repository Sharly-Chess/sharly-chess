from abc import ABC, abstractmethod

from common.i18n import _
from data.tournament import Tournament
from utils.date_time import format_date, format_time
from utils.entity import IdentifiableEntity


class CRUploadStatus(IdentifiableEntity, ABC):
    @abstractmethod
    def tooltip_message(self, tournament: Tournament) -> str | None:
        """Tooltip explaining the status of the tournament."""

    @property
    @abstractmethod
    def badge_kind(self) -> str:
        """The kind of the badge showing the status (see components.badge)."""


class NeverUploadedCRUploadStatus(CRUploadStatus):
    @staticmethod
    def static_id() -> str:
        return 'NEVER'

    @staticmethod
    def static_name() -> str:
        return _('Never uploaded')

    @property
    def badge_kind(self) -> str:
        return 'neutral'

    def tooltip_message(self, tournament: Tournament) -> str | None:
        return None


class UpToDateCRUploadStatus(CRUploadStatus):
    @staticmethod
    def static_id() -> str:
        return 'UP_TO_DATE'

    @staticmethod
    def static_name() -> str:
        return _('Up to date')

    def tooltip_message(self, tournament: Tournament) -> str | None:
        return _('No changes detected since the last upload.')

    @property
    def badge_kind(self) -> str:
        return 'success'


class ModifiedCRUploadStatus(CRUploadStatus):
    @staticmethod
    def static_id() -> str:
        return 'MODIFIED'

    @staticmethod
    def static_name() -> str:
        return _('Modified')

    def tooltip_message(self, tournament: Tournament) -> str | None:
        return _('Tournament has been modified since the last upload.')

    @property
    def badge_kind(self) -> str:
        return 'info'


class PendingCRUploadStatus(CRUploadStatus):
    @staticmethod
    def static_id() -> str:
        return 'PENDING'

    @staticmethod
    def static_name() -> str:
        return _('Pending')

    def tooltip_message(self, tournament: Tournament) -> str | None:
        return _('Tournament upload has been planned.')

    @property
    def badge_kind(self) -> str:
        return 'neutral'


class OngoingCRUploadStatus(CRUploadStatus):
    @staticmethod
    def static_id() -> str:
        return 'ONGOING'

    @staticmethod
    def static_name() -> str:
        return _('Ongoing')

    def tooltip_message(self, tournament: Tournament) -> str | None:
        return _('Tournament is currently being uploaded.')

    @property
    def badge_kind(self) -> str:
        return 'info'


class FailureCRUploadStatus(CRUploadStatus, ABC):
    @staticmethod
    def static_name() -> str:
        return _('Failure')

    @property
    def badge_kind(self) -> str:
        return 'danger'

    @property
    @abstractmethod
    def details(self) -> str:
        """Reason why the upload failed, displayed in the tooltip."""

    def tooltip_message(self, tournament: Tournament) -> str | None:
        from plugins.chess_results.utils import CRUtils

        last_attempt_at = CRUtils.get_tournament_plugin_data(
            tournament
        ).last_upload_attempt_at
        assert last_attempt_at is not None
        return _(
            'Last upload attempt failed on {last_attempt_date} '
            'at {last_attempt_time} (details: {details}).'
        ).format(
            last_attempt_date=format_date(last_attempt_at.date()),
            last_attempt_time=format_time(last_attempt_at),
            details=self.details,
        )


class NetworkFailureCRUploadStatus(FailureCRUploadStatus):
    @staticmethod
    def static_id() -> str:
        return 'NETWORK_FAILURE'

    @property
    def details(self) -> str:
        return _('no internet connection')


class UnexpectedFailureCRUploadStatus(FailureCRUploadStatus):
    @staticmethod
    def static_id() -> str:
        return 'UNEXPECTED_FAILURE'

    @property
    def details(self) -> str:
        return _('consult the logs')


class FinishedFailureCRUploadStatus(FailureCRUploadStatus):
    @staticmethod
    def static_id() -> str:
        return 'FINISHED_FAILURE'

    @property
    def details(self) -> str:
        return _('tournament finished, upload no longer possible')


class AccountRequiredFailureCRUploadStatus(FailureCRUploadStatus):
    @staticmethod
    def static_id() -> str:
        return 'ACCOUNT_REQUIRED'

    @property
    def details(self) -> str:
        return _(
            'sign in to Sharly-Chess.com in the Chess-Results.com window '
            'to upload a new tournament'
        )


class OwnerRequiredFailureCRUploadStatus(FailureCRUploadStatus):
    @staticmethod
    def static_id() -> str:
        return 'OWNER_REQUIRED'

    @property
    def details(self) -> str:
        return _(
            'choose who the tournaments are uploaded for in the '
            'Chess-Results.com window'
        )


class AccountFailureCRUploadStatus(FailureCRUploadStatus):
    @staticmethod
    def static_id() -> str:
        return 'ACCOUNT_FAILURE'

    @property
    def details(self) -> str:
        return _('Sharly-Chess.com could not be reached, it will be tried again')


class ClaimConflictFailureCRUploadStatus(FailureCRUploadStatus):
    @staticmethod
    def static_id() -> str:
        return 'CLAIM_CONFLICT'

    @property
    def details(self) -> str:
        return _(
            'another computer is creating this tournament on Chess-Results.com, '
            'it will be tried again'
        )


class NotAllowedFailureCRUploadStatus(FailureCRUploadStatus):
    @staticmethod
    def static_id() -> str:
        return 'NOT_ALLOWED'

    @property
    def details(self) -> str:
        return _(
            'the tournament belongs on Sharly-Chess.com to an owner your account '
            'may not upload for'
        )


class AttachMismatchFailureCRUploadStatus(FailureCRUploadStatus):
    @staticmethod
    def static_id() -> str:
        return 'ATTACH_MISMATCH'

    @property
    def details(self) -> str:
        return _(
            'Chess-Results.com refused the tournament attached: it was created '
            'under another creator ID. Choose the owner it was uploaded for, then '
            'attach it again'
        )
