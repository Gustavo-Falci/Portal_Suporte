from django.core.exceptions import ValidationError
from django.http import HttpRequest
from django_otp.admin import OTPAdminAuthenticationForm, OTPAdminSite


class PortalAdminAuthenticationForm(OTPAdminAuthenticationForm):
    """Login do admin: senha + token TOTP, só para superusuário.

    No portal, is_staff marca consultor; por isso o is_staff que o Django
    exige por padrão não basta. A recusa usa a mesma mensagem de credencial
    inválida para não revelar que a senha do consultor estava certa.
    """

    def confirm_login_allowed(self, user) -> None:
        super().confirm_login_allowed(user)
        if not user.is_superuser:
            raise ValidationError(
                self.error_messages["invalid_login"],
                code="invalid_login",
                params={"username": self.username_field.verbose_name},
            )


class PortalAdminSite(OTPAdminSite):
    """admin.site do projeto: superusuário ativo verificado por 2FA (TOTP)."""

    login_form = PortalAdminAuthenticationForm

    def __init__(self, name: str = "admin") -> None:
        # Mantém o namespace "admin" (reverse("admin:...") continua valendo).
        super().__init__(name)

    def has_permission(self, request: HttpRequest) -> bool:
        user = request.user
        verificado = getattr(user, "is_verified", lambda: False)()
        return bool(user.is_active and user.is_superuser and verificado)
