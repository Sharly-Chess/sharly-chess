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
from data.screens.screen_types import SliderScreenType
from data.screens.slider import (
    AddedImages,
    Slider,
    SliderError,
    SliderLibrary,
    SliderSettings,
    SliderTransition,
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
from web.slider_images import slider_image_response
from web.uploads import discard_upload, store_upload
from web.utils import RequestUtils

#: The names of the files that a message or a modal lists at most.
MAX_LISTED_FILES: int = 10
#: What replaces the id of the tab for the sidebar, on the pages of the sliders.
SLIDERS_ADMIN_TAB: str = 'sliders'


class SliderAdminController(BaseEventAdminController):
    """The library and the editor of the sliders. They are available for all
    the events, but the accounts belong to an event: the pages are those of
    the event they are opened from, or those of the application for its
    administrator."""

    # Litestar declares `guards` on `Controller` as an instance variable, so
    # it cannot be narrowed to a class variable here.
    guards = [OptionalEventGuard(), ActionGuard(AuthAction.MANAGE_SLIDERS)]  # noqa: RUF012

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
                | {'admin_event_tab': SLIDERS_ADMIN_TAB}
                | context,
            )
        from web.controllers.admin.index_admin_controller import IndexAdminController

        return HTMXTemplate(
            template_name='admin/sliders/page.html',
            context=IndexAdminController.admin_shell_context(AdminWebContext(request))
            | {'admin_tab': SLIDERS_ADMIN_TAB}
            | context,
        )

    @classmethod
    def _library_page(cls, request: HTMXRequest) -> HTMXTemplate:
        return cls._page(
            request, 'sliders/library.html', {'sliders': SliderLibrary.sliders()}
        )

    @classmethod
    def _editor_page(
        cls,
        request: HTMXRequest,
        slider: Slider,
        *,
        data: dict[str, str] | None = None,
        errors: dict[str, str] | None = None,
        image_notes: list[tuple[str, str]] | None = None,
        push_url: bool = False,
    ) -> HTMXTemplate:
        response = cls._page(
            request,
            'sliders/editor.html',
            {
                'slider': slider,
                'data': WebContext.values_dict_to_form_data(
                    {
                        'name': slider.name,
                        'description': slider.description,
                        'creator': slider.creator,
                    }
                    | slider.settings.fields
                )
                | (data or {}),
                'slider_settings_class': SliderSettings,
                'slider_transition_options': SliderTransition.options(),
                'slider_formats': {
                    '16/9': _('Landscape 16:9'),
                    '4/3': _('Landscape 4:3'),
                    '9/16': _('Portrait 16:9'),
                    '3/4': _('Portrait 4:3'),
                },
                'errors': errors or {},
                'image_notes': image_notes or [],
            },
        )
        if push_url:
            response.headers['HX-Push-Url'] = request.app.route_reverse(
                'admin-slider', **{**request.path_params, 'slider_id': slider.id}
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
    def _slider(slider_id: str) -> Slider:
        try:
            return Slider.load(slider_id)
        except SliderError as error:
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
        cls, request: HTMXRequest, slider_id: str, change: Callable[[], Any]
    ) -> HTMXTemplate:
        """Changes the images of a slider, and shows it again with what became
        of the files added, if any."""
        cls._slider(slider_id)
        notes: list[tuple[str, str]] = []
        try:
            result = await cls._in_thread(change)
            if isinstance(result, AddedImages):
                notes = cls._added_notes(result)
        except SliderError as error:
            notes = [('danger', str(error))]
        cls._announce(request)
        return cls._editor_page(request, cls._slider(slider_id), image_notes=notes)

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

    @get(path=['/event/{event_uniq_id:str}/sliders', '/sliders'], name='admin-sliders')
    async def htmx_admin_sliders(self, request: HTMXRequest) -> Template:
        return self._library_page(request)

    @get(
        path=[
            '/slider-create-modal/{event_uniq_id:str}',
            '/slider-create-modal',
        ],
        name='admin-slider-create-modal',
    )
    async def htmx_admin_slider_create_modal(self, request: HTMXRequest) -> Template:
        return self._modal(request, 'slider-create', {})

    @post(
        path=[
            '/slider-create/{event_uniq_id:str}',
            '/slider-create',
        ],
        name='admin-slider-create',
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_slider_create(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str], Body(media_type=RequestEncodingType.URL_ENCODED)
        ],
    ) -> Template:
        try:
            slider = SliderLibrary.create(data.get('name', ''))
        except SliderError as error:
            return self._modal(
                request, 'slider-create', {'data': data, 'errors': {'name': str(error)}}
            )
        return self._editor_page(request, slider, push_url=True)

    @get(
        path=[
            '/slider-duplicate-modal/{event_uniq_id:str}/{slider_id:str}',
            '/slider-duplicate-modal/{slider_id:str}',
        ],
        name='admin-slider-duplicate-modal',
    )
    async def htmx_admin_slider_duplicate_modal(
        self, request: HTMXRequest, slider_id: FromPath[str]
    ) -> Template:
        slider = self._slider(slider_id)
        return self._modal(
            request,
            'slider-duplicate',
            {
                'slider': slider,
                'data': {'name': SliderLibrary.unused_name(slider.name)},
            },
        )

    @post(
        path=[
            '/slider-duplicate/{event_uniq_id:str}/{slider_id:str}',
            '/slider-duplicate/{slider_id:str}',
        ],
        name='admin-slider-duplicate',
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_slider_duplicate(
        self,
        request: HTMXRequest,
        slider_id: FromPath[str],
        data: Annotated[
            dict[str, str], Body(media_type=RequestEncodingType.URL_ENCODED)
        ],
    ) -> Template:
        source = self._slider(slider_id)
        try:
            slider = await self._in_thread(
                SliderLibrary.duplicate, slider_id, data.get('name', '')
            )
        except SliderError as error:
            return self._modal(
                request,
                'slider-duplicate',
                {'slider': source, 'data': data, 'errors': {'name': str(error)}},
            )
        return self._editor_page(request, slider, push_url=True)

    @get(
        path=[
            '/slider-delete-modal/{event_uniq_id:str}/{slider_id:str}',
            '/slider-delete-modal/{slider_id:str}',
        ],
        name='admin-slider-delete-modal',
    )
    async def htmx_admin_slider_delete_modal(
        self, request: HTMXRequest, slider_id: FromPath[str]
    ) -> Template:
        event = self._event(request)
        return self._modal(
            request,
            'slider-delete',
            {
                'slider': self._slider(slider_id),
                'slider_screens': [
                    screen
                    for screen in (event.sorted_basic_screens if event else [])
                    if screen.stored_screen
                    and screen.stored_screen.slider_id == slider_id
                ],
            },
        )

    @delete(
        path=[
            '/slider-delete/{event_uniq_id:str}/{slider_id:str}',
            '/slider-delete/{slider_id:str}',
        ],
        name='admin-slider-delete',
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_slider_delete(
        self, request: HTMXRequest, slider_id: FromPath[str]
    ) -> Template:
        slider = self._slider(slider_id)
        SliderLibrary.delete(slider_id)
        self._announce(request)
        Message.success(
            request, _('Slider [{name}] has been deleted.').format(name=slider.name)
        )
        return self._library_page(request)

    @get(
        path=[
            '/slider-export/{event_uniq_id:str}/{slider_id:str}',
            '/slider-export/{slider_id:str}',
        ],
        name='admin-slider-export',
    )
    async def htmx_admin_slider_export(
        self, request: HTMXRequest, slider_id: FromPath[str]
    ) -> File:
        self._slider(slider_id)
        filename, content = await self._in_thread(SliderLibrary.export_zip, slider_id)
        with NamedTemporaryFile(delete=False, mode='wb', suffix='.zip') as file:
            file.write(content)
        return File(path=file.name, filename=filename)

    @post(
        path=[
            '/slider-import/{event_uniq_id:str}',
            '/slider-import',
        ],
        name='admin-slider-import',
        status_code=HTTP_200_OK,
        request_max_body_size=None,
    )
    async def htmx_admin_slider_import(self, request: HTMXRequest) -> Template:
        files = await self._uploaded_files(request)
        try:
            if not files:
                raise SliderError(_('No file was uploaded.'))
            slider = await self._in_thread(SliderLibrary.import_zip, files[0])
        except SliderError as error:
            Message.error(request, str(error))
            return self._library_page(request)
        finally:
            for file in files:
                discard_upload(file)
        self._announce(request)
        return self._editor_page(request, slider, push_url=True)

    # The images outside the events, where those who only manage the screens of
    # one do not go.
    @get(
        path='/slider-image/{slider_id:str}/{image_id:str}',
        name='admin-slider-library-image',
        cache_control=CacheControlHeader(private=True, max_age=86400),
    )
    async def htmx_admin_slider_library_image(
        self, slider_id: FromPath[str], image_id: FromPath[str]
    ) -> File:
        return slider_image_response(SliderLibrary.find(slider_id), image_id)

    @get(
        path=[
            '/slider-image-modal/{event_uniq_id:str}/{slider_id:str}/{image_id:str}',
            '/slider-image-modal/{slider_id:str}/{image_id:str}',
        ],
        name='admin-slider-image-modal',
    )
    async def htmx_admin_slider_image_modal(
        self, request: HTMXRequest, slider_id: FromPath[str], image_id: FromPath[str]
    ) -> Template:
        slider = self._slider(slider_id)
        image = next(
            (image for image in slider.shown_images if image.id == image_id), None
        )
        if image is None:
            raise NotFoundException(f'No image [{image_id}] in slider [{slider_id}].')
        return self._modal(request, 'slider-image', {'slider': slider, 'image': image})

    # -------------------------------------------------------------------- editor

    @get(
        path=[
            '/event/{event_uniq_id:str}/sliders/{slider_id:str}',
            '/sliders/{slider_id:str}',
        ],
        name='admin-slider',
    )
    async def htmx_admin_slider(
        self, request: HTMXRequest, slider_id: FromPath[str]
    ) -> Template:
        self._slider(slider_id)
        slider = await self._in_thread(SliderLibrary.read_colors, slider_id)
        return self._editor_page(request, slider)

    @patch(
        path=[
            '/slider-update/{event_uniq_id:str}/{slider_id:str}',
            '/slider-update/{slider_id:str}',
        ],
        name='admin-slider-update',
    )
    async def htmx_admin_slider_update(
        self,
        request: HTMXRequest,
        slider_id: FromPath[str],
        data: Annotated[
            dict[str, str], Body(media_type=RequestEncodingType.URL_ENCODED)
        ],
    ) -> Template:
        slider = self._slider(slider_id)
        errors: dict[str, str] = {}
        settings = SliderScreenType.read_settings(data, errors)
        if not errors:
            try:
                slider = SliderLibrary.update(
                    slider_id,
                    data.get('name', ''),
                    SliderSettings.from_fields(settings),
                    description=data.get('description', ''),
                    creator=data.get('creator', ''),
                )
            except SliderError as error:
                errors['name'] = str(error)
        if errors:
            # An unticked switch is not sent.
            return self._editor_page(
                request, slider, data={'slider_random': 'off'} | data, errors=errors
            )
        self._announce(request)
        Message.success(
            request, _('Slider [{name}] has been updated.').format(name=slider.name)
        )
        return self._editor_page(request, slider)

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
            '/slider-images-add/{event_uniq_id:str}/{slider_id:str}',
            '/slider-images-add/{slider_id:str}',
        ],
        name='admin-slider-images-add',
        status_code=HTTP_200_OK,
        request_max_body_size=None,
    )
    async def htmx_admin_slider_images_add(
        self, request: HTMXRequest, slider_id: FromPath[str]
    ) -> Template:
        """Adds the images uploaded, and those of the archives uploaded."""
        self._slider(slider_id)
        files = await self._uploaded_files(request)

        try:
            return await self._change(
                request,
                slider_id,
                lambda: SliderLibrary.add_files(slider_id, files),
            )
        finally:
            for file in files:
                discard_upload(file)

    @staticmethod
    def _add_url_image(slider_id: str, url: str) -> AddedImages:
        """Downloads the image of a URL into a slider, which keeps the image
        and not its URL. Raises a ``SliderError`` when it cannot be shown."""
        if not url.lower().startswith(('http://', 'https://')) or not validators.url(
            url
        ):
            raise SliderError(
                _('Invalid URL [{background_image}].').format(background_image=url)
            )
        try:
            response = get_remote_file(url)
        except requests.RequestException as error:
            raise SliderError(
                _('URL [{url}] did not respond (error: [{error}]).').format(
                    url=url, error=str(error)
                )
            ) from error
        if response.status_code != 200:
            raise SliderError(
                _('URL [{url}] responded code [{code}].').format(
                    url=url, code=response.status_code
                )
            )
        name = Path(unquote(urlsplit(url).path)).name
        if 'svg' in response.headers.get('Content-Type', ''):
            name = f'{Path(name).stem or "image"}.svg'
        added = SliderLibrary.add_image(slider_id, name, response.content)
        if not added.count:
            raise SliderError(_('URL [{url}] is not that of an image.').format(url=url))
        return added

    @post(
        path=[
            '/slider-url-add/{event_uniq_id:str}/{slider_id:str}',
            '/slider-url-add/{slider_id:str}',
        ],
        name='admin-slider-url-add',
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_slider_url_add(
        self,
        request: HTMXRequest,
        slider_id: FromPath[str],
        data: Annotated[
            dict[str, str], Body(media_type=RequestEncodingType.URL_ENCODED)
        ],
    ) -> Template:
        slider = self._slider(slider_id)
        url = data.get('url', '').strip()
        try:
            added = await self._in_thread(self._add_url_image, slider_id, url)
        except SliderError as error:
            return self._editor_page(
                request,
                slider,
                data={'url': url},
                errors={'url': str(error)},
            )
        self._announce(request)
        return self._editor_page(
            request, self._slider(slider_id), image_notes=self._added_notes(added)
        )

    @patch(
        path=[
            '/slider-images-reorder/{event_uniq_id:str}/{slider_id:str}',
            '/slider-images-reorder/{slider_id:str}',
        ],
        name='admin-slider-images-reorder',
    )
    async def htmx_admin_slider_images_reorder(
        self,
        request: HTMXRequest,
        slider_id: FromPath[str],
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        image_ids = self._image_ids(data, 'image_ids')
        return await self._change(
            request,
            slider_id,
            lambda: SliderLibrary.reorder_images(slider_id, image_ids),
        )

    @patch(
        path=[
            '/slider-images-sort/{event_uniq_id:str}/{slider_id:str}',
            '/slider-images-sort/{slider_id:str}',
        ],
        name='admin-slider-images-sort',
    )
    async def htmx_admin_slider_images_sort(
        self, request: HTMXRequest, slider_id: FromPath[str]
    ) -> Template:
        return await self._change(
            request, slider_id, lambda: SliderLibrary.sort_images(slider_id)
        )

    # The images to remove are sent in the body: there may be too many of them
    # for an address.
    @post(
        path=[
            '/slider-images-remove-modal/{event_uniq_id:str}/{slider_id:str}',
            '/slider-images-remove-modal/{slider_id:str}',
        ],
        name='admin-slider-images-remove-modal',
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_slider_images_remove_modal(
        self,
        request: HTMXRequest,
        slider_id: FromPath[str],
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        """Asks to confirm the removal of the images selected."""
        slider = self._slider(slider_id)
        image_ids = self._image_ids(data, 'selected_ids')
        images = [image for image in slider.images if image.id in image_ids]
        return self._modal(
            request,
            'slider-images-remove',
            {
                'slider': slider,
                'images': images,
                'image_names': self._listed([image.file for image in images]),
            },
        )

    @post(
        path=[
            '/slider-images-remove/{event_uniq_id:str}/{slider_id:str}',
            '/slider-images-remove/{slider_id:str}',
        ],
        name='admin-slider-images-remove',
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_slider_images_remove(
        self,
        request: HTMXRequest,
        slider_id: FromPath[str],
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        image_ids = self._image_ids(data, 'removed_ids')
        response = await self._change(
            request,
            slider_id,
            lambda: SliderLibrary.remove_images(slider_id, image_ids),
        )
        # Only the images are drawn again, which leaves the modal open.
        response.headers['HX-Trigger'] = 'close_modal'
        return response
