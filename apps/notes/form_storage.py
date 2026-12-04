"""Private, unguessable paths; snapshots are only served after authorization."""
from uuid import uuid4


def form_snapshot_path(instance, filename):
    return f'{instance.organization_id}/note-forms/{instance.note_id}/{uuid4().hex}.pdf'
