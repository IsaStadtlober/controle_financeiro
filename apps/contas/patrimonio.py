"""Cálculos do patrimônio.

Patrimônio = saldos das contas ativas + valor atual dos investimentos cadastrados.
Se um investimento está ligado a uma conta do tipo "Investimento", o valor aplicado dele
já está dentro do saldo dessa conta: esse trecho sai do saldo e passa a valer o valor atual
(assim o mesmo dinheiro não é contado duas vezes).
Os saldos continuam sendo calculados (nunca guardados); só o histórico mensal é gravado.
"""
from datetime import date
from decimal import Decimal

from django.db.models import Q, Sum

from apps.dashboard.services import add_months, totais
from apps.lancamentos.models import Lancamento

from .models import Conta, Investimento, PatrimonioHistorico
from .services import saldos

ZERO = Decimal("0")


def composicao():
    """Divide o patrimônio em grupos: disponível, reserva, benefícios (VR/VA) e investimentos."""
    contas = list(Conta.objects.filter(ativa=True))
    saldo_de = saldos(contas)

    # Quanto de cada conta já virou posição (investimento cadastrado e ligado à conta).
    aplicado_na_conta = {}
    ligados = (
        Investimento.objects.filter(conta__isnull=False)
        .order_by()
        .values_list("conta")
        .annotate(t=Sum("valor_aplicado"))
    )
    for conta_id, total in ligados:
        aplicado_na_conta[conta_id] = total or ZERO

    disponivel = reserva = caixa_investimento = beneficios = ZERO
    por_conta = []
    for conta in contas:
        saldo = saldo_de[conta.pk]
        por_conta.append({"conta": conta, "saldo": saldo})
        if conta.tipo == Conta.Tipo.RESERVA:
            reserva += saldo
        elif conta.tipo == Conta.Tipo.INVESTIMENTO:
            # só o que ainda NÃO virou posição; o resto entra pelo valor atual abaixo
            caixa_investimento += saldo - aplicado_na_conta.get(conta.pk, ZERO)
        elif conta.tipo in Conta.TIPOS_BENEFICIO:
            beneficios += saldo
        else:  # corrente, poupança, carteira
            disponivel += saldo

    posicoes = Investimento.objects.aggregate(aplicado=Sum("valor_aplicado"), atual=Sum("valor_atual"))
    aplicado, atual = posicoes["aplicado"] or ZERO, posicoes["atual"] or ZERO
    investimentos = caixa_investimento + atual

    return {
        "por_conta": por_conta,
        "disponivel": disponivel,
        "reserva": reserva,
        "beneficios": beneficios,
        "investimentos": investimentos,
        "caixa_investimento": caixa_investimento,
        "posicoes_aplicado": aplicado,
        "posicoes_atual": atual,
        "rentabilidade": (atual - aplicado) / aplicado * 100 if aplicado else None,
        "total": disponivel + reserva + investimentos,
    }


def movimentos_investimento(limite=15):
    """Aportes (entrada) e retiradas (saída) das contas do tipo Investimento.

    São as transferências que entram ou saem dessas contas. Transferência entre duas
    contas de investimento não é aporte nem retirada, só muda o dinheiro de lugar.
    """
    ids = set(
        Conta.objects.filter(tipo=Conta.Tipo.INVESTIMENTO, ativa=True).values_list("pk", flat=True)
    )
    vazio = {"itens": [], "aportes": ZERO, "retiradas": ZERO}
    if not ids:
        return vazio

    transferencias = (
        Lancamento.objects.filter(tipo=Lancamento.Tipo.TRANSFERENCIA)
        .filter(Q(conta__in=ids) | Q(conta_destino__in=ids))
        .select_related("conta", "conta_destino")
        .order_by("-data", "-id")
    )

    itens, aportes, retiradas = [], ZERO, ZERO
    for t in transferencias:
        entra = t.conta_destino_id in ids
        sai = t.conta_id in ids
        if entra and not sai:
            sentido = "aporte"
            aportes += t.valor
        elif sai and not entra:
            sentido = "retirada"
            retiradas += t.valor
        else:
            sentido = "interna"
        itens.append({"lancamento": t, "sentido": sentido})

    return {"itens": itens[:limite], "aportes": aportes, "retiradas": retiradas}


def cobertura_da_reserva(reserva, hoje=None, meses=3):
    """Quantos meses de despesas a reserva cobre (média dos últimos meses completos)."""
    hoje = hoje or date.today()
    fim = hoje.replace(day=1)
    media = totais(add_months(fim, -meses), fim)["despesas"] / meses
    return reserva / media if media else None


def registrar_snapshot(hoje=None):
    """Grava (ou atualiza) a foto do patrimônio do mês. Devolve (registro, foi_criado)."""
    hoje = hoje or date.today()
    c = composicao()
    return PatrimonioHistorico.objects.update_or_create(
        mes=hoje.replace(day=1),
        defaults={
            "disponivel": c["disponivel"],
            "reserva": c["reserva"],
            "investimentos": c["investimentos"],
            "total": c["total"],
        },
    )


def historico_para_grafico(limite=24):
    registros = list(PatrimonioHistorico.objects.order_by("-mes")[:limite])[::-1]
    return {
        "rotulos": [f"{r.mes:%m/%y}" for r in registros],
        "total": [float(r.total) for r in registros],
        "disponivel": [float(r.disponivel) for r in registros],
        "reserva": [float(r.reserva) for r in registros],
        "investimentos": [float(r.investimentos) for r in registros],
    }