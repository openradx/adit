from codemirror.widgets import CodeMirror
from django.utils.safestring import mark_safe


class JsonEditor(CodeMirror):
    """A code editor for JSON."""

    def __init__(self) -> None:
        super().__init__(mode={"name": "javascript", "json": True})

    def render(self, name, value, attrs=None, renderer=None):
        # CodeMirror escapes the value, but returns the HTML as an ordinary string,
        # which a template would escape once more
        return mark_safe(super().render(name, value, attrs, renderer))
