import re
from typing import cast

from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from adit.core.fields import DicomNodeChoiceField
from adit.core.models import DicomNode
from adit.core.types import StudyParams
from adit.core.utils.dicom_utils import person_name_to_dicom
from adit.core.validators import (
    no_backslash_char_validator,
    no_control_chars_validator,
    no_wildcard_chars_validator,
    uid_chars_validator,
    validate_modalities,
)

from .models import SelectiveTransferJob

id_validators = [
    no_backslash_char_validator,
    no_control_chars_validator,
    no_wildcard_chars_validator,
]


class SelectiveTransferJobForm(forms.ModelForm):
    pseudonym = forms.CharField(
        required=False,
        max_length=64,
        validators=[no_backslash_char_validator, no_control_chars_validator],
    )
    patient_id = forms.CharField(required=False, max_length=64, label="Patient ID")
    patient_name = forms.CharField(required=False, max_length=324)
    patient_birth_date = forms.DateField(
        required=False,
        label="Birth date",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    study_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    modality = forms.CharField(required=False, max_length=16)
    accession_number = forms.CharField(required=False, max_length=32, label="Accession #")

    class Meta:
        model = SelectiveTransferJob
        fields = (
            "urgent",
            "trial_protocol_id",
            "trial_protocol_name",
            "pseudonym",
            "archive_password",
            "archive_format",
            "send_finished_mail",
            "convert_to_nifti",
            "patient_id",
            "patient_name",
            "patient_birth_date",
            "study_date",
            "modality",
            "accession_number",
        )
        labels = {
            "trial_protocol_id": "Trial ID",
            "trial_protocol_name": "Trial name",
            "send_finished_mail": "Send Email when job is finished",
            "convert_to_nifti": "Convert to NIfTI",
        }
        help_texts = {
            "urgent": ("Prioritize this transfer job."),
            "archive_format": (
                "A ZIP file can be opened without additional software, but its encryption is easy "
                "to break and its folder names (with the pseudonym or patient ID) are readable "
                "without the password. Use 7z if the data leaves the hospital. To open it, a "
                "program such as 7-Zip is needed."
            ),
        }

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop("user")
        self.action = kwargs.pop("action", "")
        self.advanced_options_collapsed = kwargs.pop("advanced_options_collapsed")

        super().__init__(*args, **kwargs)

        if not self.user.has_perm("selective_transfer.can_process_urgently"):
            del self.fields["urgent"]

        self.fields["archive_format"].required = False

        self.fields["source"] = DicomNodeChoiceField("source", self.user)
        self.fields["destination"] = DicomNodeChoiceField("destination", self.user)

    def clean_source(self):
        source = cast(DicomNode, self.cleaned_data["source"])
        if not source.is_accessible_by_user(self.user, "source"):
            raise ValidationError(_("You do not have access to this source."))
        return source

    def clean_destination(self):
        destination = cast(DicomNode, self.cleaned_data["destination"])
        if not destination.is_accessible_by_user(self.user, "destination"):
            raise ValidationError(_("You do not have access to this destination."))
        return destination

    def clean_pseudonym(self):
        pseudonym: str = self.cleaned_data["pseudonym"]
        if self.action == "transfer":
            # We only validate if a pseudonym must be set if the user starts
            # to transfer and not when just querying for studies
            can_transfer_unpseudonymized = self.user.has_perm(
                "selective_transfer.can_transfer_unpseudonymized"
            )
            if not pseudonym and not can_transfer_unpseudonymized:
                raise ValidationError(_("This field is required."))
        return pseudonym

    def clean_archive_format(self):
        return self.cleaned_data["archive_format"] or SelectiveTransferJob.ArchiveFormat.ZIP

    def clean_patient_name(self):
        patient_name: str = self.cleaned_data["patient_name"]
        return person_name_to_dicom(patient_name, add_wildcards=True)

    def clean_modality(self):
        modality: str = self.cleaned_data["modality"]
        modilities = re.split(r"\s*,\s*", modality)

        if len(modilities) == 0:
            return ""
        if len(modilities) == 1:
            return modilities[0]
        return modilities

    def clean(self):
        destination: DicomNode | None = self.cleaned_data.get("destination")
        if not destination or destination.node_type != DicomNode.NodeType.FOLDER:
            self.cleaned_data["archive_password"] = ""
            self.cleaned_data["convert_to_nifti"] = False

        return self.cleaned_data


class DownloadPathParamsValidationForm(forms.Form):
    server_id = forms.CharField(validators=id_validators)
    patient_id = forms.CharField(validators=id_validators)
    study_uid = forms.CharField(validators=[uid_chars_validator])


class DownloadQueryParamsValidationForm(forms.Form):
    study_date = forms.DateField(
        required=True,
        input_formats=["%Y%m%d"],  # matches `|date:'Ymd'`
    )
    study_time = forms.TimeField(
        required=True,
        input_formats=["%H%M%S"],  # matches `|date:'His'`
    )
    study_modalities = forms.CharField(
        required=False,
        max_length=64,
        validators=[validate_modalities],
    )
    pseudonym = forms.CharField(
        required=False,
        max_length=64,
        validators=[no_backslash_char_validator, no_control_chars_validator],
    )
    trial_protocol_id = forms.CharField(
        required=False,
        max_length=64,
        validators=[no_backslash_char_validator, no_control_chars_validator],
    )
    trial_protocol_name = forms.CharField(
        required=False,
        max_length=64,
        validators=[no_backslash_char_validator, no_control_chars_validator],
    )

    def clean_study_modalities(self):
        data = self.cleaned_data.get("study_modalities")
        if not data:
            return []
        # Convert comma-separated string to list
        return [m.strip() for m in data.split(",") if m.strip()]

    def to_study_params(self) -> StudyParams:
        return StudyParams(**self.cleaned_data)
