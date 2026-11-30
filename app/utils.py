"""Helpers compartilhados entre rotas, auth, serializers e config."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


# ═══════════════════════════════════════════════════════════════
# CONSTANTES
# ═══════════════════════════════════════════════════════════════

MONEY_QUANTUM = Decimal("0.01")

# `Decimal.adjusted()` = expoente do dígito mais significativo, definido
# como `exp + len(digits) - 1` para valores não-nulos (0 para zero).
#
#   Decimal("1e15").adjusted()  == 15
#   Decimal("1e16").adjusted()  == 16
#   Decimal("1e-15").adjusted() == -15
#
# Rejeitar `adjusted() >= 16` equivale a rejeitar |x| >= 10^16.
# Rejeitar `adjusted() < -15` equivale a rejeitar 0 < |x| < 10^-15.
# Esses limites cobrem toda a faixa útil de dinheiro (NUMERIC(12,2)
# chega a ~10^10) e barram notação científica absurda como `1e999999`
# ou `1e-999999` ANTES de qualquer comparação com `minimum`/`maximum`,
# sem depender de otimização do interpretador.
_MAX_ADJUSTED = 16   # rejeita >= 16 (i.e., |x| >= 10^16)
_MIN_ADJUSTED = -15  # rejeita <  -15 (i.e., 0 < |x| < 10^-15)

_TRUTHY = {"1", "true", "yes", "y", "sim", "s", "on"}
_FALSY  = {"0", "false", "no",  "n", "não", "nao", "off", ""}


# ═══════════════════════════════════════════════════════════════
# DATA / HORA
# ═══════════════════════════════════════════════════════════════

def utcnow() -> datetime:
    """Retorna datetime *naive* em UTC (padrão do banco).

    ✏️ ÚNICO lugar onde `utcnow` é definido. `models/__init__.py`
    deve fazer `from ..utils import utcnow` em vez de duplicar — duas
    cópias da mesma função com o mesmo nome divergem no primeiro
    refactor.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _require_datetime(value, caller: str) -> None:
    """Falha cedo se o caller passar algo que não é datetime/None.

    Evita ``AttributeError: 'date' object has no attribute 'tzinfo'``
    no meio de um serializer, onde o traceback aponta para o lugar
    errado.
    """
    if value is not None and not isinstance(value, datetime):
        raise TypeError(
            f"{caller} espera datetime ou None, recebeu {type(value).__name__}"
        )


def naive_utc(value: datetime | None) -> datetime | None:
    """Normaliza qualquer datetime para naive-UTC.

    - None → None
    - naive → assume que já é UTC, devolve igual
    - aware → converte para UTC e remove tzinfo

    Usado em auth.py para comparar expiração de tokens com `utcnow()`.
    """
    _require_datetime(value, "naive_utc")
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def iso_utc(value: datetime | None) -> str | None:
    """Serializa datetime (naive ou aware) com offset explícito.

    Sem offset, o JS interpreta a string como *local time* e desloca o
    fuso do usuário — ex.: pedido às 10:30 em SP aparece como 13:30.

    Datetimes naive são assumidos UTC (padrão do banco). Datetimes
    aware preservam o offset original — o caller é responsável por
    normalizar com ``naive_utc`` ou ``.astimezone(UTC)`` se quiser
    forçar saída em UTC.
    """
    _require_datetime(value, "iso_utc")
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


# ═══════════════════════════════════════════════════════════════
# DINHEIRO
# ═══════════════════════════════════════════════════════════════

def money(value, default: Decimal = Decimal("0.00")) -> Decimal:
    """Única função de dinheiro do projeto. Retorna ``Decimal`` em centavos.

    ✏️ BREAKING: antes retornava ``float``. Ver seção de migração.
    ✏️ Rejeita ``NaN`` / ``Infinity`` / notação científica absurda
       (``1e999999``, ``1e-999999``) — antes esses vazavam silenciosamente
       e propagavam pela aritmética (``100 + nan == nan``, quebrando
       qualquer validação ``> 0`` a jusante).

    Aceita ``None``, ``int``, ``float``, ``str`` e ``Decimal``. ``None`` e
    ``""`` retornam ``default``. Qualquer outro valor é convertido via
    ``str()`` antes de virar ``Decimal`` — isso evita que ``0.1`` (float)
    vire ``0.1000000000000000055...`` e descasque comparações com colunas
    ``Numeric(12, 2)`` do banco.

    Para colunas nullable (``Coupon.max_discount``, ``Service.price``…)
    use ``money_or_none`` — ``money(None)`` colapsa para ``Decimal("0.00")``
    e transforma "sem teto" em "teto zero" silenciosamente.

    Args:
        value: entrada bruta.
        default: valor de retorno quando ``value`` é ``None`` ou ``""``.
    """
    if value is None or value == "":
        return default

    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"valor monetário inválido: {value!r}")
        return value.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)

    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"valor monetário inválido: {value!r}") from exc

    if not parsed.is_finite():
        raise ValueError(f"valor monetário inválido: {value!r}")

    adj = parsed.adjusted()
    if adj >= _MAX_ADJUSTED or adj < _MIN_ADJUSTED:
        raise ValueError(
            f"valor monetário fora do intervalo permitido: {value!r}"
        )

    return parsed.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)


def money_or_none(value) -> Decimal | None:
    """Como ``money``, mas ``None`` / ``""`` ficam ``None``.

    ✏️ NOVO. Use em colunas nullable onde ``NULL`` significa "não
    definido / sem limite" — ex.: ``Coupon.max_discount``,
    ``Service.price``, ``Service.hourly_rate``. Sem isso, um payload que
    OMITE o campo ``max_discount`` silenciosamente vira ``0.00`` e
    transforma "sem teto" em "teto zero".
    """
    if value is None or value == "":
        return None
    return money(value)


# Alias para a camada de models (que usa ``as_money`` desde a
# reformulação de ``models/__init__.py``).
as_money = money


# ═══════════════════════════════════════════════════════════════
# BOOLEANO
# ═══════════════════════════════════════════════════════════════

def as_bool(value, default: bool = False) -> bool:
    """Interpreta bool-ish. Aceita pt-BR (``sim``) e en-US (``yes``).

    ✏️ MUDANÇA DE SEMÂNTICA: ``default`` agora cobre **dois** casos:

    1. ``value is None``
    2. ``value`` é string não reconhecida (nem truthy nem falsy) —
       ex.: ``"talvez"``, ``"TBD"``, ``"unknown"``.

    Antes o ``default`` só valia para ``None``; uma string desconhecida
    caía sempre em ``False``, o que tornava ``as_bool(x, default=True)``
    enganoso. Agora ``default=True`` significa literalmente "assume
    True na dúvida", que é o que se espera em feature flags.
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in _TRUTHY:
        return True
    if s in _FALSY:
        return False
    return default


# ═══════════════════════════════════════════════════════════════
# NUMÉRICO (uso geral — para dinheiro prefira `money`)
# ═══════════════════════════════════════════════════════════════

def parse_decimal(
    value,
    field: str,
    *,
    minimum: Decimal | None = None,
    maximum: Decimal | None = None,
    places: int | None = None,
) -> Decimal:
    """Converte entrada para Decimal rejeitando não-finitos e fora de faixa.

    Rejeita NaN/Infinity, notação científica absurda (``1e999999``,
    ``1e-999999``) e valores que violem ``minimum``/``maximum``.

    ✏️ NÃO É PARA DINHEIRO. ``parse_decimal`` não quantiza por padrão e
    aceita precisão arbitrária — útil para taxas de comissão, percentuais
    e quantidades com ``places`` explícito. Para dinheiro use ``money()``,
    que quantiza em centavos automaticamente.

    ✏️ NÃO aceita vírgula decimal (``"1,5"``). Se a entrada vier de
    formulário humano em pt-BR, normalize antes (``value.replace(",", ".")``).

    Args:
        value: entrada bruta (str, int, float, Decimal, None).
        field: nome legível — **use o nome da env ou da coluna**, para
            que a mensagem de erro identifique a origem (ex.:
            ``"DELIVERY_FEE_PER_STORE"`` em vez de ``"frete"``).
        minimum: piso (inclusive). ``None`` = sem piso. **Não rejeita
            negativos por padrão** — caller decide, para não quebrar
            ajustes/estornos que legitimamente usam valores negativos.
        maximum: teto (inclusive). ``None`` = sem teto.
        places: ✏️ se fornecido, quantiza para ``places`` casas decimais
            (round half up) **antes** de checar ``minimum``/``maximum``.
            Isso garante que a verificação de faixa opere sobre o valor
            final — ``maximum=Decimal("0.005")`` não deixa passar
            ``0.005`` que quantizaria para ``0.01``.

    Raises:
        ValueError: se a entrada não for Decimal finito, estiver fora
            dos limites de sanidade, ou violar ``minimum``/``maximum``
            após quantização.
    """
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field} inválido: {value!r}") from exc

    if not parsed.is_finite():
        raise ValueError(f"{field} inválido: {value!r}")

    adj = parsed.adjusted()
    if adj >= _MAX_ADJUSTED or adj < _MIN_ADJUSTED:
        raise ValueError(f"{field} fora do intervalo permitido: {value!r}")

    if places is not None:
        quantum = Decimal(1).scaleb(-places)  # 10 ** -places
        parsed = parsed.quantize(quantum, rounding=ROUND_HALF_UP)
        if parsed == 0:
            parsed = abs(parsed)  # evita "-0.00"

    if minimum is not None and parsed < minimum:
        raise ValueError(f"{field} não pode ser menor que {minimum}")
    if maximum is not None and parsed > maximum:
        raise ValueError(f"{field} não pode ser maior que {maximum}")

    return parsed