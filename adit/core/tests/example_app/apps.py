from django.apps import AppConfig
from django.db.models.signals import post_migrate


class ExampleAppConfig(AppConfig):
    name = "adit.core.tests.example_app"

    def ready(self):
        register_app()

        # Put calls to db stuff in this signal handler
        post_migrate.connect(init_db, sender=self)


def register_app():
    from adit.core.site import register_dicom_processor
    from adit.core.utils.model_utils import get_model_label

    from .models import ExampleTransferTask
    from .processors import ExampleProcessor

    register_dicom_processor(get_model_label(ExampleTransferTask), ExampleProcessor)


def init_db(sender, **kwargs):
    from .models import ExampleAppSettings

    if not ExampleAppSettings.objects.exists():
        ExampleAppSettings.objects.create()
