import io

import qrcode
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django_otp.plugins.otp_totp.models import TOTPDevice

from tickets.models import Cliente


class Command(BaseCommand):
    help = (
        "Cadastra o 2FA (TOTP) de um superusuário para o admin e mostra o "
        "QR code no terminal para escanear no app autenticador."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument("email", help="E-mail do superusuário.")
        parser.add_argument(
            "--substituir", action="store_true",
            help="Apaga os dispositivos existentes (celular perdido/trocado) e cria um novo.",
        )

    def handle(self, *args, **options) -> None:
        email = options["email"].strip()
        try:
            user = Cliente.objects.get(email__iexact=email)
        except Cliente.DoesNotExist:
            raise CommandError(f"Usuário não encontrado: {email}")
        except Cliente.MultipleObjectsReturned:
            raise CommandError(f"Mais de um usuário com o e-mail {email}.")

        if not (user.is_active and user.is_superuser):
            raise CommandError("Só superusuário ativo pode entrar no admin; nada foi criado.")

        with transaction.atomic():
            existentes = TOTPDevice.objects.filter(user=user)
            if existentes.exists():
                if not options["substituir"]:
                    raise CommandError(
                        "Usuário já tem 2FA. Use --substituir para trocar o dispositivo."
                    )
                existentes.delete()
            device = TOTPDevice.objects.create(user=user, name="admin", confirmed=True)

        url = device.config_url
        qr = qrcode.QRCode(border=1)
        qr.add_data(url)
        buffer = io.StringIO()
        qr.print_ascii(out=buffer, invert=True)

        self.stdout.write(buffer.getvalue())
        self.stdout.write(f"\nSe não der para escanear, cadastre manualmente no app:\n{url}\n")
        self.stdout.write(self.style.SUCCESS(
            f"2FA cadastrado para {user.username}. No login do admin: senha + código de 6 dígitos do app."
        ))
