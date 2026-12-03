"""Authenticated entry pages for the two learning libraries."""

from pathlib import Path

from fastapi import Depends
from fastapi.responses import HTMLResponse


PAGE = Path(__file__).with_name('web') / 'learning-libraries.html'


def register_learning_library_pages(app, identity):
    @app.get('/dev/scripts/', include_in_schema=False)
    @app.get('/dev/storyboards/', include_in_schema=False)
    def learning_library_page(owner=Depends(identity)):
        return HTMLResponse(PAGE.read_text(encoding='utf-8'))
