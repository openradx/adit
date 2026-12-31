from typing import cast

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files import File
from django.utils.translation import gettext_lazy as _

from adit.core.errors import BatchFileContentError, BatchFileFormatError, BatchFileSizeError
from adit.core.fields import DicomNodeChoiceField, RestrictedFileField
from adit.core.models import DicomNode

from .models import BatchQueryJob, BatchQueryTask
from .parsers import BatchQueryFileParser


class BatchQueryJobForm(forms.ModelForm):
    batch_file = RestrictedFileField(
        max_upload_size=5242880,
        label="Batch file",
        help_text=(
            "The Excel file (*.xlsx) which contains the data for the queries. "
            "See [Help] for how to format this file."
        ),
    )
    tasks: list[BatchQueryTask]

    class Meta:
        model = BatchQueryJob
        fields = (
            "urgent",
            "project_name",
            "project_description",
            "batch_file",
            "send_finished_mail",
        )
        labels = {
            "send_finished_mail": "Send Email when job is finished",
        }
        help_texts = {
            "urgent": ("Prioritize this query job."),
        }

    def __init__(self, *args, **kwargs):
        self.batch_file_errors = None
        self.batch_file_warning: str | None = None
        self.tasks = []
        self.save_tasks = None

        self.user = kwargs.pop("user")

        super().__init__(*args, **kwargs)

        self.fields["source"] = DicomNodeChoiceField("source", self.user)

        if not self.user.has_perm("batch_query.can_process_urgently"):
            del self.fields["urgent"]

        self.max_batch_size = settings.MAX_BATCH_QUERY_SIZE if not self.user.is_staff else None

        if self.max_batch_size is not None:
            self.fields[
                "batch_file"
            ].help_text = f"Maximum {self.max_batch_size} tasks per query job!"

    def clean_source(self):
        source = cast(DicomNode, self.cleaned_data["source"])
        if not source.is_accessible_by_user(self.user, "source"):
            raise ValidationError(_("You do not have access to this source."))
        return source

    def clean_batch_file(self):
        batch_file: File = self.cleaned_data["batch_file"]
        parser = BatchQueryFileParser()

        try:
            self.tasks = parser.parse(batch_file, self.max_batch_size)
        except BatchFileFormatError:
            raise ValidationError("Invalid Excel (.xlsx) file.")
        except BatchFileSizeError as err:
            raise ValidationError(
                f"Too many batch tasks (max. {self.max_batch_size} tasks)"
            ) from err
        except BatchFileContentError as err:
            self.batch_file_errors = err
            raise ValidationError("Invalid batch file.") from err

        self.batch_file_warning = parser.get_number_warning()

        return batch_file

    def _save_tasks(self, job):
        for task in self.tasks:
            task.job = job
            task.source = self.cleaned_data["source"]

        BatchQueryTask.objects.bulk_create(self.tasks)

    def save(self, commit=True):
        job = super().save(commit=commit)

        if commit:
            self._save_tasks(job)
        else:
            # If not committing, add a method to the form to allow deferred
            # saving of query tasks.
            self.save_tasks = self._save_tasks

        return job
