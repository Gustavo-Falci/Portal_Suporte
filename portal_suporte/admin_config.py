from django.contrib.admin.apps import AdminConfig


class PortalAdminConfig(AdminConfig):
    """Troca o admin.site padrão pelo PortalAdminSite (superuser + 2FA).

    Fica fora de tickets/ porque INSTALLED_APPS importa este módulo antes do
    registro de apps: não pode importar models (nem forms de auth) aqui.
    """

    default_site = "tickets.admin_site.PortalAdminSite"
