"""Generate both plans offline. The only room codes and list ID here are synthetic."""

import json
from pathlib import Path
from uuid import UUID

from fileroute.clients.googleforms import GoogleForms
from fileroute.clients.sharepointforms import SharePointForms
from fileroute.descriptor import load
from fileroute.forms import plan_forms
from fileroute.models import ServiceType

ROOT = Path(__file__).resolve().parent
PROVIDERS = {
    ServiceType.GOOGLE_DRIVE: GoogleForms(
        "room",
        {
            "Reschedule": ["R101", "R102"],
            "Repeat": ["R101", "R102"],
            "Cancel": ["R205"],
        },
    ),
    ServiceType.SHAREPOINT: SharePointForms(
        "subject", "room", UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    ),
}


def generate():
    return plan_forms(
        load(ROOT / "catalog.yaml"), "reservations", root=ROOT, providers=PROVIDERS
    )


if __name__ == "__main__":
    print(json.dumps(generate(), indent=2, ensure_ascii=False))
