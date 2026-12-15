from django.core.management.base import BaseCommand, CommandError

from core.services.proconnect import ProConnectService
from core.utils.logs_helpers import log_command_event

CHOICES = {"on": True, "off": False}


def log_event(info: str):
    log_command_event(command_name="proconnect_for_all_users", info=info)


class Command(BaseCommand):
    help = (
        "ProConnect exigé de tous les utilisateurs (on) ou des super-administrateurs "
        "seulement (off), comme « Connexion ProConnect » dans Utilisateurs. Sans argument : l'état actuel. "
        "Recours quand plus aucun super-administrateur ne peut se connecter."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "state", nargs="?", choices=list(CHOICES), help="on, off, ou rien"
        )

    def handle(self, *args, **options):
        if options["state"] is not None:
            try:
                ProConnectService.set_required_for_all_users(
                    required=CHOICES[options["state"]], user=None
                )
            except ValueError as error:
                log_event(str(error))
                raise CommandError(str(error)) from error

        settings = ProConnectService.get_settings()
        who = (
            "tous les utilisateurs"
            if settings["required_for_all_users"]
            else "super-administrateurs seulement"
        )
        inactive = (
            ""
            if settings["enabled"]
            else f" (sans effet : ProConnect inactif, {settings['configuration_problem']})"
        )
        log_event(f"ProConnect exigé de {who}{inactive}")
