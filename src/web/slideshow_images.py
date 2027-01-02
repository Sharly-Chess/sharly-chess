"""The images of the slideshows, as the browsers ask for them."""

import mimetypes

from litestar.exceptions import NotFoundException
from litestar.response import File

from data.screens.slideshow import Slideshow


def slideshow_image_response(slideshow: Slideshow | None, image_id: str) -> File:
    """The file of an image of *slideshow*. Only the images its list names are
    served."""
    image = slideshow.image(image_id) if slideshow else None
    path = slideshow.image_path(image) if slideshow and image else None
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
