from django.template import Library

from ..models import MassTransferVolume

register = Library()


@register.filter
def volume_status_css_class(status: str) -> str:
    css_classes = {
        MassTransferVolume.Status.PENDING: "text-secondary",
        MassTransferVolume.Status.EXPORTED: "text-info",
        MassTransferVolume.Status.CONVERTED: "text-success",
        MassTransferVolume.Status.SKIPPED: "text-muted",
        MassTransferVolume.Status.ERROR: "text-danger",
    }
    return css_classes.get(MassTransferVolume.Status(status), "text-secondary")
