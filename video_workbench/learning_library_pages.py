"""Authenticated entry pages for the learning libraries."""

from html import escape
from pathlib import Path
from string import Template

from fastapi import Depends, Request, Response
from fastapi.responses import FileResponse, HTMLResponse

from service_auth import issue_csrf


WEB = Path(__file__).with_name('web')
GALLERY_CSS = Path(__file__).with_name('animation_lab_web') / 'method-gallery.css'


def register_learning_library_pages(app, identity, *, listener_identity, local_mode):
    def render_page(name, request, response, owner, library):
        template = Template((WEB / name).read_text(encoding='utf-8'))
        token = issue_csrf(request, response, local_mode=local_mode)
        return template.substitute(csrf_token=escape(token), owner=escape(owner),
                                   learning_available=str(library.engine is not None).lower())

    @app.get('/assets/animation-method-gallery.css', include_in_schema=False)
    def learning_gallery_styles():
        return FileResponse(GALLERY_CSS, media_type='text/css')

    @app.get('/dev/scripts/', response_class=HTMLResponse, include_in_schema=False)
    def script_learning_page(request: Request, response: Response, owner=Depends(identity)):
        return render_page('script-learning.html', request, response, owner, app.state.narrative_learning)

    @app.get('/dev/storyboards/', response_class=HTMLResponse, include_in_schema=False)
    def storyboard_learning_page(request: Request, response: Response, owner=Depends(identity)):
        return render_page('storyboard-learning.html', request, response, owner, app.state.narrative_learning)

    @app.get('/dev/sounds/', response_class=HTMLResponse, include_in_schema=False)
    def sound_learning_page(request: Request, response: Response, owner=Depends(identity)):
        return render_page('sound-learning.html', request, response, owner, app.state.sound_learning)

    @app.get('/dev/sounds/review/', response_class=HTMLResponse, include_in_schema=False)
    def sound_pause_review_page(request: Request, response: Response, owner=Depends(listener_identity)):
        response.headers['Cache-Control'] = 'private, no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        return render_page('sound-pause-review.html', request, response, owner, app.state.sound_learning)
