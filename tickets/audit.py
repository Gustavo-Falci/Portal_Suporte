import logging
from typing import Any

logger = logging.getLogger("portal.audit")


def mascarar_email(valor: Any) -> str:
    """`gustavo@empresa.com` -> `gu***@empresa.com`, para log.

    Sem `@` (ex.: senha digitada no campo de e-mail) mantém só 2 caracteres.
    O domínio fica: ajuda a saber de qual cliente é a falha de login.
    """
    texto = str(valor or "").strip()
    if not texto:
        return ""
    local, arroba, dominio = texto.partition("@")
    return f"{local[:2]}***{arroba}{dominio}"


def registrar(user: Any, acao: str) -> None:
    """Registra uma ação de negócio: `user=<username|anon> <acao>`."""
    nome = getattr(user, "username", None) or "anon"
    logger.info(f"user={nome} {acao}")
