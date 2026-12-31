from django import forms

from adit.core.fields import DicomNodeChoiceField
from adit.core.validators import no_backslash_char_validator, no_control_chars_validator


class UploadForm(forms.Form):
    pseudonym = forms.CharField(
        required=True,
        max_length=64,
        validators=[no_backslash_char_validator, no_control_chars_validator],
        label="Patient Pseudonym",
    )

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop("user")
        self.action = kwargs.pop("action")

        super().__init__(*args, **kwargs)

        self.fields["destination"] = DicomNodeChoiceField("destination", self.user)
        self.fields["pseudonym"].required = True
        self.fields["destination"].required = True
