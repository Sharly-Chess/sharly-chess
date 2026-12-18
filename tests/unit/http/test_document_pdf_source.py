"""The page the web engine of the computer renders a document from."""

import pytest
from litestar.testing import TestClient

from web.controllers.document_pdf_source_controller import DocumentPdfSources


@pytest.mark.unit
def test_a_document_runs_nothing_and_stays_on_its_page(lan: TestClient):
    token = DocumentPdfSources.add(
        '<meta HTTP-EQUIV="refresh" content="0; url=/"><p>Éléonore</p>'
    )
    response = lan.get(f'/document-pdf-source/{token}')
    DocumentPdfSources.discard(token)
    policy = response.headers['content-security-policy']
    assert "default-src 'none'" in policy
    assert 'script-src' not in policy
    assert '<meta data-http-equiv=' in response.text
    assert '<p>Éléonore</p>' in response.text
    assert 'charset=utf-8' in response.headers['content-type']
