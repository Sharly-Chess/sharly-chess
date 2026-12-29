"""The images of the sliders, as the browsers ask for them."""

import mimetypes

from litestar.exceptions import NotFoundException
from litestar.response import File

from data.screens.slider import Slider


def slider_image_response(slider: Slider | None, image_id: str) -> File:
    """The file of an image of *slider*. Only the images its list names are
    served."""
    image = slider.image(image_id) if slider else None
    path = slider.image_path(image) if slider and image else None
    if path is None:
        raise NotFoundException('Image not found.')
    media_type, _encoding = mimetypes.guess_type(path.name)
    return File(
        path=path,
        filename=path.name,
        content_disposition_type='inline',
        media_type={'.svg': 'image/svg+xml', '.webp': 'image/webp'}.get(
            path.suffix.lower(), media_type or 'application/octet-stream'
        ),
        headers={
            # A drawing may hold scripts, run when it is opened by itself.
            'Content-Security-Policy': (
                "default-src 'none'; img-src data:; style-src 'unsafe-inline'; sandbox"
            ),
            'X-Content-Type-Options': 'nosniff',
        },
    )
