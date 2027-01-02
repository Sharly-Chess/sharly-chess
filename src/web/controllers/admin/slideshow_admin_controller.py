import asyncio
from collections.abc import Callable
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Any
from urllib.parse import unquote, urlsplit

import requests
import validators
from litestar import delete, get, patch, post
from litestar.datastructures import CacheControlHeader, UploadFile
from litestar.enums import RequestEncodingType
from litestar.exceptions import NotFoundException
from litestar.params import Body, FromPath
from litestar.plugins.htmx import HTMXRequest, HTMXTemplate
from litestar.response import File, Template
from litestar.status_codes import HTTP_200_OK

from common.i18n import _, get_locale, locale_set_to, ngettext
from common.remote_file import get_remote_file
from data.access_levels.actions import AuthAction
from data.event import Event
from data.screens.screen_types import SlideshowScreenType
from data.screens.slideshow import (
    AddedImages,
    Slideshow,
    SlideshowError,
    SlideshowLibrary,
    SlideshowSettings,
    SlideshowColumnsTransition,
    SlideshowTransition,
)
from web.channels import notify_changes
from web.controllers.admin.base_admin_controller import AdminWebContext
from web.controllers.admin.base_event_admin_controller import (
    BaseEventAdminController,
    BaseEventAdminWebContext,
)
from web.controllers.base_controller import WebContext
from web.guards import ActionGuard, OptionalEventGuard
from web.messages import Message
from web.slideshow_images import slideshow_image_response
from web.uploads import discard_upload, store_upload
from web.utils import RequestUtils

#: The names of the files that a message or a modal lists at most.
MAX_LISTED_FILES: int = 10
#: What replaces the id of the tab for the sidebar, on the pages of the slideshows.
SLIDESHOWS_ADMIN_TAB: str = 'slideshows'


class SlideshowAdminController(BaseEventAdminController):
    """The library and the editor of the slideshows. They are available for all
    the events, but the accounts belong to an event: the pages are those of
    the event they are opened from, or those of the application for its
    administrator."""

    # Litestar declares `guards` on `Controller` as an instance variable, so
    # it cannot be narrowed to a class variable here.
    guards = [OptionalEventGuard(), ActionGuard(AuthAction.MANAGE_SLIDESHOWS)]  # noqa: RUF012

    # ----------------------------------------------------------------- rendering

    @staticmethod
    def _page(
        request: HTMXRequest, template: str, context: dict[str, Any]
    ) -> HTMXTemplate:
        context = {'library_template': template, 'errors': {}} | context
        # The pages are outside the tabs: the sidebar highlights their button.
        if 'event_uniq_id' in request.path_params:
            return HTMXTemplate(
                template_name='admin/event_layout.html',
                context=BaseEventAdminWebContext(request).template_context
                | {'admin_event_tab': SLIDESHOWS_ADMIN_TAB}
                | context,
            )
        from web.controllers.admin.index_admin_controller import IndexAdminController

        return HTMXTemplate(
            template_name='admin/slideshows/page.html',
            context=IndexAdminController.admin_shell_context(AdminWebContext(request))
            | {'admin_tab': SLIDESHOWS_ADMIN_TAB}
            | context,
        )

    @classmethod
    def _library_page(cls, request: HTMXRequest) -> HTMXTemplate:
        return cls._page(
            request,
            'slideshows/library.html',
            {'slideshows': SlideshowLibrary.slideshows()},
        )

    @classmethod
    def _editor_page(
        cls,
        request: HTMXRequest,
        slideshow: Slideshow,
        *,
        data: dict[str, str] | None = None,
        errors: dict[str, str] | None = None,
        image_notes: list[tuple[str, str]] | None = None,
        push_url: bool = False,
    ) -> HTMXTemplate:
        response = cls._page(
            request,
            'slideshows/editor.html',
            {
                'slideshow': slideshow,
                'data': WebContext.values_dict_to_form_data(
                    {
                        'name': slideshow.name,
                        'description': slideshow.description,
                        'creator': slideshow.creator,
                    }
                    | slideshow.settings.fields
                )
                | (data or {}),
                'slideshow_settings_class': SlideshowSettings,
                'slideshow_transition_options': SlideshowTransition.options(),
                'slideshow_columns_transition_options': SlideshowColumnsTransition.options(),
                'slideshow_formats': SlideshowSettings.preview_formats(),
                'errors': errors or {},
                'image_notes': image_notes or [],
            },
        )
        if push_url:
            response.headers['HX-Push-Url'] = request.app.route_reverse(
                'admin-slideshow',
                **{**request.path_params, 'slideshow_id': slideshow.id},
            )
        return response

    @classmethod
    def _modal(
        cls, request: HTMXRequest, modal: str, context: dict[str, Any]
    ) -> HTMXTemplate:
        web_context = (
            BaseEventAdminWebContext(request)
            if 'event_uniq_id' in request.path_params
            else AdminWebContext(request)
        )
        return cls._render_modal(
            'admin/modals.html',
            web_context.template_context
            | {'modal': modal, 'data': {}, 'errors': {}}
            | context,
        )

    @staticmethod
    def _slideshow(slideshow_id: str) -> Slideshow:
        try:
            return Slideshow.load(slideshow_id)
        except SlideshowError as error:
            raise NotFoundException(str(error)) from None

    @staticmethod
    def _event(request: HTMXRequest) -> Event | None:
        return RequestUtils.get_optional_event(request)

    @staticmethod
    def _announce(request: HTMXRequest) -> None:
        """Has the screens of the event drawn again; those of the other events
        see the change the next time they ask for one."""
        if event_uniq_id := request.path_params.get('event_uniq_id'):
            notify_changes(event_uniq_id, [], screens=True)

    @staticmethod
    async def _in_thread[**P, T](
        function: Callable[P, T], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        """Runs *function* in a worker thread, with the messages of its errors
        in the language of the request: the locale is that of a thread."""
        locale = get_locale()

        def run() -> T:
            with locale_set_to(locale):
                return function(*args, **kwargs)

        return await asyncio.to_thread(run)

    @classmethod
    async def _change(
        cls, request: HTMXRequest, slideshow_id: str, change: Callable[[], Any]
    ) -> HTMXTemplate:
        """Changes the images of a slideshow, and shows it again with what became
        of the files added, if any."""
        cls._slideshow(slideshow_id)
        notes: list[tuple[str, str]] = []
        try:
            result = await cls._in_thread(change)
            if isinstance(result, AddedImages):
                notes = cls._added_notes(result)
        except SlideshowError as error:
            notes = [('danger', str(error))]
        cls._announce(request)
        return cls._editor_page(
            request, cls._slideshow(slideshow_id), image_notes=notes
        )

    @staticmethod
    def _listed(names: list[str]) -> str:
        """The names of files, the first ones when there are many."""
        return ', '.join(names[:MAX_LISTED_FILES]) + (
            '…' if len(names) > MAX_LISTED_FILES else ''
        )

    @staticmethod
    def _image_ids(data: dict[str, str | list[str]], field: str) -> list[str]:
        """The images a form names, a single one not being sent as a list."""
        image_ids = data.get(field, [])
        return [image_ids] if isinstance(image_ids, str) else image_ids

    @classmethod
    def _added_notes(cls, added: AddedImages) -> list[tuple[str, str]]:
        notes: list[tuple[str, str]] = []
        if added.count:
            notes.append(
                (
                    'info',
                    ngettext(
                        '{count} image has been added.',
                        '{count} images have been added.',
                        added.count,
                    ).format(count=added.count),
                )
            )
        if added.ignored:
            notes.append(
                (
                    'warning',
                    ngettext(
                        '{count} file is not an image and was ignored: {names}',
                        '{count} files are not images and were ignored: {names}',
                        len(added.ignored),
                    ).format(
                        count=len(added.ignored), names=cls._listed(added.ignored)
                    ),
                )
            )
        return notes

    # ------------------------------------------------------------------- library

    @get(
        path=['/event/{event_uniq_id:str}/slideshows', '/slideshows'],
        name='admin-slideshows',
    )
    async def htmx_admin_slideshows(self, request: HTMXRequest) -> Template:
        return self._library_page(request)

    @get(
        path=[
            '/slideshow-create-modal/{event_uniq_id:str}',
            '/slideshow-create-modal',
        ],
        name='admin-slideshow-create-modal',
    )
    async def htmx_admin_slideshow_create_modal(self, request: HTMXRequest) -> Template:
        return self._modal(request, 'slideshow-create', {})

    @post(
        path=[
            '/slideshow-create/{event_uniq_id:str}',
            '/slideshow-create',
        ],
        name='admin-slideshow-create',
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_slideshow_create(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str], Body(media_type=RequestEncodingType.URL_ENCODED)
        ],
    ) -> Template:
        try:
            slideshow = SlideshowLibrary.create(data.get('name', ''))
        except SlideshowError as error:
            return self._modal(
                request,
                'slideshow-create',
                {'data': data, 'errors': {'name': str(error)}},
            )
        return self._editor_page(request, slideshow, push_url=True)

    @get(
        path=[
            '/slideshow-duplicate-modal/{event_uniq_id:str}/{slideshow_id:str}',
            '/slideshow-duplicate-modal/{slideshow_id:str}',
        ],
        name='admin-slideshow-duplicate-modal',
    )
    async def htmx_admin_slideshow_duplicate_modal(
        self, request: HTMXRequest, slideshow_id: FromPath[str]
    ) -> Template:
        slideshow = self._slideshow(slideshow_id)
        return self._modal(
            request,
            'slideshow-duplicate',
            {
                'slideshow': slideshow,
                'data': {'name': SlideshowLibrary.unused_name(slideshow.name)},
            },
        )

    @post(
        path=[
            '/slideshow-duplicate/{event_uniq_id:str}/{slideshow_id:str}',
            '/slideshow-duplicate/{slideshow_id:str}',
        ],
        name='admin-slideshow-duplicate',
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_slideshow_duplicate(
        self,
        request: HTMXRequest,
        slideshow_id: FromPath[str],
        data: Annotated[
            dict[str, str], Body(media_type=RequestEncodingType.URL_ENCODED)
        ],
    ) -> Template:
        source = self._slideshow(slideshow_id)
        try:
            slideshow = await self._in_thread(
                SlideshowLibrary.duplicate, slideshow_id, data.get('name', '')
            )
        except SlideshowError as error:
            return self._modal(
                request,
                'slideshow-duplicate',
                {'slideshow': source, 'data': data, 'errors': {'name': str(error)}},
            )
        return self._editor_page(request, slideshow, push_url=True)

    @get(
        path=[
            '/slideshow-delete-modal/{event_uniq_id:str}/{slideshow_id:str}',
            '/slideshow-delete-modal/{slideshow_id:str}',
        ],
        name='admin-slideshow-delete-modal',
    )
    async def htmx_admin_slideshow_delete_modal(
        self, request: HTMXRequest, slideshow_id: FromPath[str]
    ) -> Template:
        event = self._event(request)
        return self._modal(
            request,
            'slideshow-delete',
            {
                'slideshow': self._slideshow(slideshow_id),
                'slideshow_screens': [
                    screen
                    for screen in (event.sorted_basic_screens if event else [])
                    if screen.stored_screen
                    and screen.stored_screen.slideshow_id == slideshow_id
                ],
            },
        )

    @delete(
        path=[
            '/slideshow-delete/{event_uniq_id:str}/{slideshow_id:str}',
            '/slideshow-delete/{slideshow_id:str}',
        ],
        name='admin-slideshow-delete',
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_slideshow_delete(
        self, request: HTMXRequest, slideshow_id: FromPath[str]
    ) -> Template:
        slideshow = self._slideshow(slideshow_id)
        SlideshowLibrary.delete(slideshow_id)
        self._announce(request)
        Message.success(
            request,
            _('Slideshow [{name}] has been deleted.').format(name=slideshow.name),
        )
        return self._library_page(request)

    @get(
        path=[
            '/slideshow-export/{event_uniq_id:str}/{slideshow_id:str}',
            '/slideshow-export/{slideshow_id:str}',
        ],
        name='admin-slideshow-export',
    )
    async def htmx_admin_slideshow_export(
        self, request: HTMXRequest, slideshow_id: FromPath[str]
    ) -> File:
        self._slideshow(slideshow_id)
        filename, content = await self._in_thread(
            SlideshowLibrary.export_zip, slideshow_id
        )
        with NamedTemporaryFile(delete=False, mode='wb', suffix='.zip') as file:
            file.write(content)
        return File(path=file.name, filename=filename)

    @post(
        path=[
            '/slideshow-import/{event_uniq_id:str}',
            '/slideshow-import',
        ],
        name='admin-slideshow-import',
        status_code=HTTP_200_OK,
        request_max_body_size=None,
    )
    async def htmx_admin_slideshow_import(self, request: HTMXRequest) -> Template:
        files = await self._uploaded_files(request)
        try:
            if not files:
                raise SlideshowError(_('No file was uploaded.'))
            slideshow = await self._in_thread(SlideshowLibrary.import_zip, files[0])
        except SlideshowError as error:
            Message.error(request, str(error))
            return self._library_page(request)
        finally:
            for file in files:
                discard_upload(file)
        self._announce(request)
        return self._editor_page(request, slideshow, push_url=True)

    # The images outside the events, where those who only manage the screens of
    # one do not go.
    @get(
        path='/slideshow-image/{slideshow_id:str}/{image_id:str}',
        name='admin-slideshow-library-image',
        cache_control=CacheControlHeader(private=True, max_age=86400),
    )
    async def htmx_admin_slideshow_library_image(
        self, slideshow_id: FromPath[str], image_id: FromPath[str]
    ) -> File:
        return slideshow_image_response(SlideshowLibrary.find(slideshow_id), image_id)

    @get(
        path=[
            '/slideshow-image-modal/{event_uniq_id:str}/{slideshow_id:str}/{image_id:str}',
            '/slideshow-image-modal/{slideshow_id:str}/{image_id:str}',
        ],
        name='admin-slideshow-image-modal',
    )
    async def htmx_admin_slideshow_image_modal(
        self, request: HTMXRequest, slideshow_id: FromPath[str], image_id: FromPath[str]
    ) -> Template:
        slideshow = self._slideshow(slideshow_id)
        image = next(
            (image for image in slideshow.shown_images if image.id == image_id), None
        )
        if image is None:
            raise NotFoundException(
                f'No image [{image_id}] in slideshow [{slideshow_id}].'
            )
        return self._modal(
            request, 'slideshow-image', {'slideshow': slideshow, 'image': image}
        )

    # -------------------------------------------------------------------- editor

    @get(
        path=[
            '/event/{event_uniq_id:str}/slideshows/{slideshow_id:str}',
            '/slideshows/{slideshow_id:str}',
        ],
        name='admin-slideshow',
    )
    async def htmx_admin_slideshow(
        self, request: HTMXRequest, slideshow_id: FromPath[str]
    ) -> Template:
        self._slideshow(slideshow_id)
        slideshow = await self._in_thread(SlideshowLibrary.read_colors, slideshow_id)
        return self._editor_page(request, slideshow)

    @patch(
        path=[
            '/slideshow-update/{event_uniq_id:str}/{slideshow_id:str}',
            '/slideshow-update/{slideshow_id:str}',
        ],
        name='admin-slideshow-update',
    )
    async def htmx_admin_slideshow_update(
        self,
        request: HTMXRequest,
        slideshow_id: FromPath[str],
        data: Annotated[
            dict[str, str], Body(media_type=RequestEncodingType.URL_ENCODED)
        ],
    ) -> Template:
        slideshow = self._slideshow(slideshow_id)
        errors: dict[str, str] = {}
        settings = SlideshowScreenType.read_settings(data, errors)
        if not errors:
            try:
                slideshow = SlideshowLibrary.update(
                    slideshow_id,
                    data.get('name', ''),
                    SlideshowSettings.from_fields(settings),
                    description=data.get('description', ''),
                    creator=data.get('creator', ''),
                )
            except SlideshowError as error:
                errors['name'] = str(error)
        if errors:
            # An unticked switch is not sent.
            return self._editor_page(
                request,
                slideshow,
                data={'slideshow_random': 'off'} | data,
                errors=errors,
            )
        self._announce(request)
        Message.success(
            request,
            _('Slideshow [{name}] has been updated.').format(name=slideshow.name),
        )
        return self._editor_page(request, slideshow)

    @staticmethod
    async def _uploaded_files(request: HTMXRequest) -> list[Path]:
        """The files of the form, stored for the time of the request."""
        form = await request.form()
        return [
            store_upload(value.filename, await value.read())
            for _key, value in form.multi_items()
            if isinstance(value, UploadFile) and value.filename
        ]

    @post(
        path=[
            '/slideshow-images-add/{event_uniq_id:str}/{slideshow_id:str}',
            '/slideshow-images-add/{slideshow_id:str}',
        ],
        name='admin-slideshow-images-add',
        status_code=HTTP_200_OK,
        request_max_body_size=None,
    )
    async def htmx_admin_slideshow_images_add(
        self, request: HTMXRequest, slideshow_id: FromPath[str]
    ) -> Template:
        """Adds the images uploaded, and those of the archives uploaded."""
        self._slideshow(slideshow_id)
        files = await self._uploaded_files(request)

        try:
            return await self._change(
                request,
                slideshow_id,
                lambda: SlideshowLibrary.add_files(slideshow_id, files),
            )
        finally:
            for file in files:
                discard_upload(file)

    @staticmethod
    def _add_url_image(slideshow_id: str, url: str) -> AddedImages:
        """Downloads the image of a URL into a slideshow, which keeps the image
        and not its URL. Raises a ``SlideshowError`` when it cannot be shown."""
        if not url.lower().startswith(('http://', 'https://')) or not validators.url(
            url
        ):
            raise SlideshowError(
                _('Invalid URL [{background_image}].').format(background_image=url)
            )
        try:
            response = get_remote_file(url)
        except requests.RequestException as error:
            raise SlideshowError(
                _('URL [{url}] did not respond (error: [{error}]).').format(
                    url=url, error=str(error)
                )
            ) from error
        if response.status_code != 200:
            raise SlideshowError(
                _('URL [{url}] responded code [{code}].').format(
                    url=url, code=response.status_code
                )
            )
        name = Path(unquote(urlsplit(url).path)).name
        if 'svg' in response.headers.get('Content-Type', ''):
            name = f'{Path(name).stem or "image"}.svg'
        added = SlideshowLibrary.add_image(slideshow_id, name, response.content)
        if not added.count:
            raise SlideshowError(
                _('URL [{url}] is not that of an image.').format(url=url)
            )
        return added

    @post(
        path=[
            '/slideshow-url-add/{event_uniq_id:str}/{slideshow_id:str}',
            '/slideshow-url-add/{slideshow_id:str}',
        ],
        name='admin-slideshow-url-add',
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_slideshow_url_add(
        self,
        request: HTMXRequest,
        slideshow_id: FromPath[str],
        data: Annotated[
            dict[str, str], Body(media_type=RequestEncodingType.URL_ENCODED)
        ],
    ) -> Template:
        slideshow = self._slideshow(slideshow_id)
        url = data.get('url', '').strip()
        try:
            added = await self._in_thread(self._add_url_image, slideshow_id, url)
        except SlideshowError as error:
            return self._editor_page(
                request,
                slideshow,
                data={'url': url},
                errors={'url': str(error)},
            )
        self._announce(request)
        return self._editor_page(
            request, self._slideshow(slideshow_id), image_notes=self._added_notes(added)
        )

    @patch(
        path=[
            '/slideshow-images-reorder/{event_uniq_id:str}/{slideshow_id:str}',
            '/slideshow-images-reorder/{slideshow_id:str}',
        ],
        name='admin-slideshow-images-reorder',
    )
    async def htmx_admin_slideshow_images_reorder(
        self,
        request: HTMXRequest,
        slideshow_id: FromPath[str],
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        image_ids = self._image_ids(data, 'image_ids')
        return await self._change(
            request,
            slideshow_id,
            lambda: SlideshowLibrary.reorder_images(slideshow_id, image_ids),
        )

    @patch(
        path=[
            '/slideshow-images-sort/{event_uniq_id:str}/{slideshow_id:str}',
            '/slideshow-images-sort/{slideshow_id:str}',
        ],
        name='admin-slideshow-images-sort',
    )
    async def htmx_admin_slideshow_images_sort(
        self, request: HTMXRequest, slideshow_id: FromPath[str]
    ) -> Template:
        return await self._change(
            request, slideshow_id, lambda: SlideshowLibrary.sort_images(slideshow_id)
        )

    # The images to remove are sent in the body: there may be too many of them
    # for an address.
    @post(
        path=[
            '/slideshow-images-remove-modal/{event_uniq_id:str}/{slideshow_id:str}',
            '/slideshow-images-remove-modal/{slideshow_id:str}',
        ],
        name='admin-slideshow-images-remove-modal',
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_slideshow_images_remove_modal(
        self,
        request: HTMXRequest,
        slideshow_id: FromPath[str],
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        """Asks to confirm the removal of the images selected."""
        slideshow = self._slideshow(slideshow_id)
        image_ids = self._image_ids(data, 'selected_ids')
        images = [image for image in slideshow.images if image.id in image_ids]
        return self._modal(
            request,
            'slideshow-images-remove',
            {
                'slideshow': slideshow,
                'images': images,
                'image_names': self._listed([image.file for image in images]),
            },
        )

    @post(
        path=[
            '/slideshow-images-remove/{event_uniq_id:str}/{slideshow_id:str}',
            '/slideshow-images-remove/{slideshow_id:str}',
        ],
        name='admin-slideshow-images-remove',
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_slideshow_images_remove(
        self,
        request: HTMXRequest,
        slideshow_id: FromPath[str],
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        image_ids = self._image_ids(data, 'removed_ids')
        response = await self._change(
            request,
            slideshow_id,
            lambda: SlideshowLibrary.remove_images(slideshow_id, image_ids),
        )
        # Only the images are drawn again, which leaves the modal open: the one
        # that shows an image goes on with the others, as long as there are any.
        if 'keep_open' not in data or not self._slideshow(slideshow_id).shown_images:
            response.headers['HX-Trigger'] = 'close_modal'
        return response
