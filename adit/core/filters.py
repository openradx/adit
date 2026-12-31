import django_filters

from .models import DicomJob, DicomTask


class DicomJobFilter(django_filters.FilterSet):
    class Meta:
        model: type[DicomJob]
        fields = ("status",)


class DicomTaskFilter(django_filters.FilterSet):
    class Meta:
        model: type[DicomTask]
        fields = ("status",)
