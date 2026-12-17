from collections.abc import Iterator
from typing import Literal

import pytest
from playwright.sync_api import APIRequestContext, Locator, Page, expect

from data.print_documents.place_cards.editor import PlaceCardTemplateEditor
from data.print_documents.place_cards.items import PlaceCardColourSquare
from data.print_documents.place_cards.template import PlaceCardTemplate
from tests.test_config import TestUtils


@pytest.fixture
def template_id(api_request_context: APIRequestContext) -> Iterator[str]:
    id_ = PlaceCardTemplateEditor.duplicate(
        'pairing_02_standard_no_flag', 'Pairing cards e2e'
    )
    yield id_
    api_request_context.delete(f'/place-card-template-delete/{id_}')


def _open_editor(page: Page, template_id: str) -> None:
    page.goto(f'/place-card-visual-editor/{template_id}')
    expect(page.locator('#place-card-canvas .pc-edit-item').first).to_be_attached()
    TestUtils.wait_for_htmx_idle(page)


def _item(page: Page, section: str) -> Locator:
    return page.locator(
        f'#place-card-canvas .pc-edit-item[data-section="{section}"] .card-item'
    )


def _shown_text(page: Page, section: str) -> Locator:
    """The text a colour square shows."""
    return _item(page, section).locator('span:not([aria-hidden])')


def _wait_for_box(page: Page, section: str, size: float) -> None:
    """Wait until an item is a square of *size* pixels."""
    page.wait_for_function(
        """([section, size]) => {
            const rect = document.querySelector(
                `#place-card-canvas [data-section="${section}"] .card-item`
            ).getBoundingClientRect();
            return Math.abs(rect.width - size) < 2 && Math.abs(rect.height - size) < 2;
        }""",
        arg=[section, size],
    )


def _drag_handle(page: Page, dx: float) -> None:
    # The card is still being centred just after the editor opens.
    page.wait_for_function(
        """() => {
            const x = document.getElementById('pc-resize-handle')
                .getBoundingClientRect().x;
            const now = performance.now();
            if (window.handleX !== x) {
                window.handleX = x;
                window.handleSince = now;
            }
            return now - window.handleSince > 300;
        }"""
    )
    box = page.locator('#pc-resize-handle').bounding_box()
    assert box
    x, y = box['x'] + box['width'] / 2, box['y'] + box['height'] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + dx, y, steps=5)
    page.mouse.up()


@pytest.mark.e2e
class TestPlaceCardEditor:
    def test_the_handle_resizes_a_colour_square(self, page: Page, template_id: str):
        _open_editor(page, template_id)
        square = _item(page, 'black_color')
        square.click()
        size = page.locator('#pc-square-size')
        expect(size).to_have_value('7.9')
        box = square.bounding_box()
        assert box
        # The item is anchored to the right: its handle is on its left.
        for dx, height in ((-box['width'], 2), (box['width'] / 2, 1.5)):
            with page.expect_response(lambda r: r.request.method == 'POST'):
                _drag_handle(page, dx)
            _wait_for_box(page, 'black_color', box['height'] * height)
        item = next(
            item
            for item in PlaceCardTemplate.load(template_id).items
            if item.id == 'black_color'
        )
        assert isinstance(item, PlaceCardColourSquare)
        assert item.size == float(size.input_value())
        assert item.size == pytest.approx(7.9 * 1.5, abs=0.3)

        size.fill('7.9')
        _wait_for_box(page, 'black_color', box['height'])
        page.locator('[data-pc-clear-size]').click()
        expect(size).to_have_value('')
        _wait_for_box(page, 'black_color', box['height'] * 10 / 7.9)

    def test_colour_squares_are_added(self, page: Page, template_id: str):
        for item in ('white_color', 'black_color'):
            PlaceCardTemplateEditor.delete_item(template_id, item)
        _open_editor(page, template_id)
        add = page.locator('[data-pc-add="square"]')
        add.click()
        expect(_shown_text(page, 'square')).to_have_text('W')
        expect(page.locator('#pc-square')).to_have_value('first')
        expect(page.locator('#pc-content')).to_have_count(0)
        size = page.locator('#pc-square-size')
        expect(size).to_have_value('')
        with page.expect_response(lambda r: r.request.method == 'POST'):
            _drag_handle(page, 30)
        expect(size).not_to_have_value('')
        dragged_size = size.input_value()
        add.click()
        expect(_shown_text(page, 'square_2')).to_have_text('B')
        expect(page.locator('#pc-square')).to_have_value('second')
        expect(size).to_have_value(dragged_size)

    @pytest.mark.parametrize('interruption', ['lost release', 'right click'])
    def test_the_handle_survives_an_interrupted_drag(
        self, page: Page, template_id: str, interruption: str
    ):
        _open_editor(page, template_id)
        _item(page, 'black_color').click()
        handle = page.locator('#pc-resize-handle')
        expect(handle).to_be_visible()
        expect(page.locator('#pc-square-size')).to_have_value('7.9')
        box = handle.bounding_box()
        assert box
        button: Literal['left', 'right'] = (
            'right' if interruption == 'right click' else 'left'
        )
        page.mouse.move(box['x'] + 5, box['y'] + 5)
        page.mouse.down(button=button)
        page.evaluate(
            """() => document.addEventListener('pointerup',
                event => event.stopImmediatePropagation(),
                {capture: true, once: true})"""
        )
        page.mouse.up(button=button)
        page.locator('#pc-canvas-host').click(position={'x': 10, 'y': 10})
        expect(handle).to_be_hidden()
        _item(page, 'number').click()
        expect(page.locator('#pc-font-size')).to_have_value('60')
        expect(handle).to_be_visible()
        with page.expect_response(lambda r: r.request.method == 'POST'):
            _drag_handle(page, 30)
        expect(page.locator('#pc-width')).not_to_have_value('')

    def test_a_colour_square_is_moved(self, page: Page, template_id: str):
        _open_editor(page, template_id)
        square = _item(page, 'white_color')
        box = square.bounding_box()
        assert box
        x, y = box['x'] + box['width'] / 2, box['y'] + box['height'] / 2
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x + 60, y + 30, steps=5)
        with page.expect_response(lambda r: r.request.method == 'POST'):
            page.mouse.up()
        page.wait_for_function(
            """([selector, x]) =>
                document.querySelector(selector).getBoundingClientRect().x > x + 40""",
            arg=[
                '#place-card-canvas [data-section="white_color"] .card-item',
                box['x'],
            ],
        )

    def test_the_handle_works_on_a_second_template(self, page: Page, template_id: str):
        """Templates opened one after the other, without reloading the page."""
        _open_editor(page, template_id)
        for _visit in range(2):
            page.locator('a, button').filter(has_text='Templates').first.click()
            link = page.locator(f'[hx-get="/place-card-visual-editor/{template_id}"]')
            link.first.click()
            expect(page.locator('#place-card-canvas')).to_be_attached()
            TestUtils.wait_for_htmx_idle(page)
        _item(page, 'white_color').click()
        expect(page.locator('#pc-square-size')).to_have_value('7.9')
        with page.expect_response(lambda r: r.request.method == 'POST'):
            _drag_handle(page, 30)
        expect(page.locator('#pc-square-size')).not_to_have_value('7.9')

    def test_the_player_of_a_colour_square_is_chosen(
        self, page: Page, template_id: str
    ):
        _open_editor(page, template_id)
        _item(page, 'white_color').click()
        expect(_shown_text(page, 'white_color')).to_have_text('W')
        page.locator('#pc-square').select_option('second', force=True)
        expect(_shown_text(page, 'white_color')).to_have_text('B')

    def test_the_text_of_a_colour_square_is_chosen(self, page: Page, template_id: str):
        _open_editor(page, template_id)
        _item(page, 'white_color').click()
        text = _shown_text(page, 'white_color')
        white = page.locator('[name="white_text"]')
        expect(white).to_have_attribute('placeholder', 'W')
        white.fill('White')
        expect(text).to_have_text('White')
        page.locator('[name="no_text"]').check()
        expect(text).to_have_text('')
        expect(white).to_be_disabled()
        page.locator('[name="no_text"]').uncheck()
        expect(text).to_have_text('White')

    def test_a_colour_square_is_as_wide_for_both_colours(
        self, page: Page, template_id: str
    ):
        texts = {'white_text': 'Whites', 'black_text': 'i'}
        for item in ('white_color', 'black_color'):
            PlaceCardTemplateEditor.patch_item(template_id, item, texts)
        _open_editor(page, template_id)
        white = _item(page, 'white_color').bounding_box()
        black = _item(page, 'black_color').bounding_box()
        assert white and black
        assert white['width'] == pytest.approx(black['width'], abs=0.1)
        assert white['width'] > white['height'] * 1.5
        shown = _shown_text(page, 'black_color').bounding_box()
        assert shown
        assert shown['x'] + shown['width'] / 2 == pytest.approx(
            black['x'] + black['width'] / 2, abs=0.5
        )

    def test_the_handle_sets_the_width_of_a_text(self, page: Page, template_id: str):
        _open_editor(page, template_id)
        _item(page, 'tournament').click()
        font_size = page.locator('#pc-font-size')
        expect(font_size).to_have_value('10')
        with page.expect_response(lambda r: r.request.method == 'POST'):
            _drag_handle(page, 60)
        expect(font_size).to_have_value('10')
        expect(page.locator('#pc-width')).not_to_have_value('')

    def test_the_colour_square_does_not_cover_the_name(
        self, page: Page, template_id: str
    ):
        _open_editor(page, template_id)
        for colour in ('white', 'black'):
            square = _item(page, f'{colour}_color').bounding_box()
            name = _item(page, f'{colour}_last_name').bounding_box()
            assert square and name
            assert square['y'] + square['height'] <= name['y'] + 1
