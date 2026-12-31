import django_filters

from adit.core.filters import DicomJobFilter, DicomTaskFilter

from .models import MassTransferJob, MassTransferTask, MassTransferVolume


class MassTransferJobFilter(DicomJobFilter):
    class Meta(DicomJobFilter.Meta):
        model = MassTransferJob


class MassTransferTaskFilter(DicomTaskFilter):
    class Meta(DicomTaskFilter.Meta):
        model = MassTransferTask


class MassTransferVolumeFilter(django_filters.FilterSet):
    class Meta:
        model = MassTransferVolume
        fields = ("status",)
