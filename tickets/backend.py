import logging
from django.conf import settings
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth import get_user_model
from django.http import HttpRequest
from typing import Optional, Any

from .audit import mascarar_email

# Configurar logger
logger = logging.getLogger(__name__)
Cliente = get_user_model()


def axes_username(request: Optional[HttpRequest], credentials: Optional[dict]) -> str:
    """Chave de usuário do axes (AXES_USERNAME_CALLABLE).

    O EmailBackend autentica por email__iexact, então 'Joao@x.com' e
    'JOAO@x.com' são a mesma conta. Sem normalizar, o axes contaria cada
    variação separadamente e o limite de tentativas seria contornável.
    """
    username = (credentials or {}).get("username")
    if username is None and request is not None:
        username = getattr(request, "POST", {}).get("username")
    return (username or "").strip().lower()


def axes_client_ip(request: HttpRequest) -> Optional[str]:
    """IP do cliente para o axes (AXES_CLIENT_IP_CALLABLE).

    Atrás do nginx, REMOTE_ADDR é sempre o do proxy. X-Real-IP só é usado com
    AXES_CONFIAR_X_REAL_IP=True, e isso só pode ser ligado quando o nginx
    SOBRESCREVE o header (proxy_set_header X-Real-IP $remote_addr); senão o
    atacante forjaria o próprio IP e ganharia tentativas ilimitadas.
    """
    if getattr(settings, "AXES_CONFIAR_X_REAL_IP", False):
        real_ip = (request.META.get("HTTP_X_REAL_IP") or "").strip()
        if real_ip:
            return real_ip
    return request.META.get("REMOTE_ADDR")


class EmailBackend(ModelBackend):

    """
    Autenticação via E-mail (Case Insensitive).
    """

    def authenticate(
        self,
        request: Optional[HttpRequest],
        username: Optional[str] = None,
        password: Optional[str] = None,
        **kwargs: Any,
    ) -> Optional[Any]:
        
        # Suporte caso o campo venha como 'email' nos kwargs
        if username is None:
            username = kwargs.get("email")

        if not username or not password:
            return None

        # E-mail mascarado no log: é PII e, quando o usuário erra o campo,
        # pode ser a própria senha.
        alvo = mascarar_email(username)
        logger.info(f"Tentativa de login para: {alvo}")

        try:
            
            # 1. Busca Case-Insensitive (__iexact)
            # Resolve o problema de 'User@Example.com' vs 'user@example.com'
            user = Cliente.objects.get(email__iexact=username)

        except Cliente.DoesNotExist:

            # 2. Mitigação de Timing Attack (Enumeração de Usuários)
            # Mesmo que o usuário não exista, rodamos um hash de senha dummy
            # para que o tempo de resposta seja similar ao de um usuário existente.
            # Isso impede que hackers descubram quais emails existem medindo o tempo.
            Cliente().set_password(password)
            logger.warning(f"Login falhou: Usuário não encontrado para {alvo}")
            return None

        except Cliente.MultipleObjectsReturned:

            # Isso indica sujeira no banco de dados (emails duplicados)
            logger.critical(
                f"INTEGRIDADE COMPROMETIDA: Múltiplos usuários com email {alvo}"
            )
            return None

        # 3. Verifica a senha e se o usuário está ativo (is_active=True)
        if user.check_password(password) and self.user_can_authenticate(user):
            logger.info(f"Login bem-sucedido para: {alvo} (user={user.username})")
            return user

        logger.warning(f"Login falhou: Senha incorreta para {alvo}")
        return None
