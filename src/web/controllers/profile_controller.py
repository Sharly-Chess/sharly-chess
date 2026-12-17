import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, VerificationError, InvalidHash
from litestar import post, get
from litestar.enums import RequestEncodingType
from litestar.params import Body, FromPath, FromQuery
from litestar.plugins.htmx import HTMXRequest
from litestar.response import Template
from litestar_htmx import HTMXTemplate, ClientRedirect

from common.i18n import _
from common.logger import get_logger
from data.account import Account
from data.event import Event
from database.sqlite.event.event_database import EventDatabase
from web.controllers.admin.base_admin_controller import AdminWebContext
from web.controllers.admin.base_event_admin_controller import BaseEventAdminWebContext
from web.controllers.base_controller import WebContext, BaseController
from web.guards import EventGuard
from web.login_attempts import login_attempts
from web.messages import Message
from web.session import (
    SessionAdminTheme,
    SessionUserAccountId,
    SessionUserAccountPasswordHash,
)
from web.session_backend import renew_session_id
from web.urls import admin_event_url

logger = get_logger()

# Verifying a password takes a processor and memory on purpose: it is done
# away from the event loop, a few at a time, for the other requests to go on.
_password_executor = ThreadPoolExecutor(
    max_workers=2, thread_name_prefix='password-verification'
)


class ProfileWebContext(BaseEventAdminWebContext):
    @classmethod
    def get_loginable_user_account_options(
        cls, loginable_user_accounts: list[Account]
    ) -> dict[str, str]:
        return {
            cls.value_to_form_data(account.id): account.full_name
            for account in loginable_user_accounts
        }


class ProfileController(BaseController):
    # Litestar declares `guards` on `Controller` as an instance variable, so
    # it cannot be narrowed to a class variable here.
    guards = [EventGuard()]  # noqa: RUF012

    @classmethod
    def _render_profile_modal(
        cls,
        web_context: AdminWebContext,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ]
        | None = None,
        errors: dict[str, str] | None = None,
    ) -> Template:
        loginable_user_account_options: dict[str, str] = {}
        if isinstance(web_context, ProfileWebContext):
            loginable_user_account_options = (
                ProfileWebContext.get_loginable_user_account_options(
                    web_context.get_admin_event().sorted_loginable_user_accounts
                )
            )
        return HTMXTemplate(
            template_name='common/profile/profile_modal.html',
            context=web_context.template_context
            | {
                'data': data or {},
                'errors': errors or {},
                'loginable_user_account_options': loginable_user_account_options,
            },
            re_target='#modal-wrapper',
        )

    @get(
        path=[
            '/profile-modal/{event_uniq_id:str}',
            '/profile-modal',
        ],
        name='profile-modal',
    )
    async def htmx_profile_modal(
        self,
        request: HTMXRequest,
        locale: FromQuery[str | None] = None,
        theme: FromQuery[str | None] = None,
    ) -> Template:
        web_context = ProfileWebContext(request)
        self.set_locale(request, locale)
        if theme in SessionAdminTheme.THEMES and not web_context.client.is_local:
            SessionAdminTheme(request).set(theme)
        return self._render_profile_modal(web_context)

    @post(
        path='/profile-login/{event_uniq_id:str}',
        name='profile-login',
    )
    async def htmx_profile_login(
        self,
        request: HTMXRequest,
        event_uniq_id: FromPath[str],
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template | ClientRedirect:
        web_context = ProfileWebContext(request)

        errors: dict[str, str] = {}
        field: str
        account_id: int | None = WebContext.form_data_to_int(
            data, field := 'account_id'
        )
        admin_event: Event = web_context.get_admin_event()
        accounts: list[Account] = admin_event.sorted_loginable_user_accounts
        if not account_id and len(accounts) == 1:
            account_id = accounts[0].id
        if not account_id:
            errors[field] = _('Please select the account.')
        else:
            password: str = WebContext.form_data_to_str(data, field := 'password') or ''
            attempt_key = (web_context.client.host, event_uniq_id, account_id)
            try:
                account: Account = admin_event.active_user_accounts_by_id[account_id]
                pw_hash = account.password_hash
                if pw_hash is None or pw_hash == '':
                    errors[field] = _(
                        'Please ask your administrator to set a password.'
                    )
                elif not login_attempts.start(attempt_key):
                    logger.warning(
                        'Too many attempts to log in as [%s] on event [%s] from [%s].',
                        account.full_name,
                        event_uniq_id,
                        web_context.client.host,
                    )
                    errors[field] = _(
                        'Too many attempts. Please try again in a few minutes.'
                    )
                    data[field] = ''
                else:
                    ph = PasswordHasher()
                    try:
                        pw_hash = account.password_hash
                        # NOTE(pascalaubry): pw_hash is None for the anonymous account
                        assert pw_hash is not None
                        # NOTE(Amaras): because of a peculiar design decision from
                        # the author of argon2-cffi, the only return value is True,
                        # all other outcomes result in an exception, and it is dangerous
                        # to change that design decision now.
                        # Therefore, if the verification does not error, then it has
                        # succeeded.
                        await asyncio.get_running_loop().run_in_executor(
                            _password_executor, ph.verify, pw_hash, password
                        )
                        # NOTE(Amaras): hashing parameters might change, either through
                        # our own choice, or when the default parameters are improved.
                        # It is thus necessary to check if a re-hashing is needed as soon
                        # as possible, and rehash the password (which we verified is correct)
                        # if parameters changed.
                        if ph.check_needs_rehash(pw_hash):
                            account.update_password(ph.hash(password))
                            # FIXME(Amaras): because there is no reference to a
                            # database inside both Account and StoredAccount,
                            # this is pretty much the only place to update it.
                            # This lack of abstraction is alright for a POC, but
                            # bad practice otherwise.
                            with EventDatabase(event_uniq_id) as event_database:
                                account.stored_account = (
                                    event_database.update_stored_account(
                                        account.stored_account
                                    )
                                )
                    except VerifyMismatchError, VerificationError:
                        logger.warning(
                            'Wrong password for [%s] on event [%s] from [%s].',
                            account.full_name,
                            event_uniq_id,
                            web_context.client.host,
                        )
                        errors[field] = _('Invalid password.')
                        data[field] = ''
                    except InvalidHash:
                        errors[field] = _(
                            'Something went wrong. Please ask your administrator to recreate your account.'
                        )
                    else:
                        login_attempts.succeed(attempt_key)
                        renew_session_id(request)
                        SessionUserAccountId(request, admin_event).set(account.id)
                        SessionUserAccountPasswordHash(request, admin_event).set(
                            account.password_hash
                        )
                        Message.success(
                            request,
                            _('Successfully logged in as [{account}].').format(
                                account=account.full_name
                            ),
                        )
                        return ClientRedirect(admin_event_url(request, event_uniq_id))
            except KeyError:
                errors['account_id'] = _('Invalid account.')

        return self._render_profile_modal(
            web_context,
            data=data,
            errors=errors,
        )

    @post(
        path='/profile-logout/{event_uniq_id:str}',
        name='profile-logout',
    )
    async def htmx_profile_logout(self, request: HTMXRequest) -> ClientRedirect:
        web_context = ProfileWebContext(request)
        event = web_context.get_admin_event()
        SessionUserAccountId(request, event).unset()
        SessionUserAccountPasswordHash(request, event).unset()
        Message.success(request, _('Successfully logged out.'))
        return ClientRedirect(admin_event_url(request, event.uniq_id))
