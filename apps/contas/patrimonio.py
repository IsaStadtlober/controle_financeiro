"""Cálculos do patrimônio.

Patrimônio = saldos das contas ativas + valor atual dos investimentos cadastrados.

Investimento ligado a uma conta do tipo "Investimento" (um por conta) é automático:
vale o que você informou na última atualização + as transferências feitas na conta
DEPOIS dessa data (aporte soma, retirada subtrai, tanto no aplicado quanto no atual).
Todo o dinheiro dessa conta é considerado parte do investimento, então não é contado
duas vezes. Os saldos das contas continuam sendo calculados (nunca guardados);
só o histórico mensal é gravado.
"""
from datetime import date
from decimal import Decimal

from django.db.models import Q, Sum

from apps.dashboard.services import add_months, totais
from apps.lancamentos.models import Lancamento

from .models import Conta, Investimento, PatrimonioHistorico
from .services import saldos

ZERO = Decimal("0")


def eh_automatico(inv):
    """True se o investimento acompanha as transferências da conta de investimento dele."""
    if not inv.conta_id or inv.conta.tipo != Conta.Tipo.INVESTIMENTO:
        return False
    return not Investimento.objects.filter(conta_id=inv.conta_id).exclude(pk=inv.pk).exists()


def _movimento_liquido(inv):
    """Aportes menos retiradas da conta, feitos depois da última atualização do investimento."""
    transferencias = Lancamento.objects.filter(
        tipo=Lancamento.Tipo.TRANSFERENCIA, data__gt=inv.atualizado_em
    )
    entradas = transferencias.filter(conta_destino_id=inv.conta_id).aggregate(t=Sum("valor"))["t"] or ZERO
    saidas = transferencias.filter(conta_id=inv.conta_id).aggregate(t=Sum("valor"))["t"] or ZERO
    return entradas - saidas


def efetivar(investimentos):
    """Soma, SÓ EM MEMÓRIA (nada é salvo), os aportes/retiradas feitos depois da última atualização."""
    for inv in investimentos:
        if not inv.atualizado_em or not eh_automatico(inv):
            continue
        movimento = _movimento_liquido(inv)
        inv.valor_aplicado = inv.valor_aplicado + movimento
        inv.valor_atual = inv.valor_atual + movimento


def posicoes():
    """Investimentos já com os aportes/retiradas somados (para exibir e totalizar)."""
    invs = list(Investimento.objects.select_related("conta"))
    efetivar(invs)
    return invs


def composicao():
    """Divide o patrimônio em grupos: disponível, reserva, benefícios (VR/VA) e investimentos."""
    contas = list(Conta.objects.filter(ativa=True))
    saldo_de = saldos(contas)

    invs = posicoes()
    automaticos = {inv.conta_id for inv in invs if eh_automatico(inv)}

    # Contas de investimento com mais de um investimento (ou ligação manual): o que já
    # virou posição (valor aplicado) sai do saldo da conta, para não contar duas vezes.
    aplicado_na_conta = {}
    for inv in invs:
        if inv.conta_id and inv.conta_id not in automaticos:
            aplicado_na_conta[inv.conta_id] = aplicado_na_conta.get(inv.conta_id, ZERO) + inv.valor_aplicado

    # Nas contas automáticas, a lista de saldos mostra o valor atual (como no banco).
    valor_exibido = {inv.conta_id: inv.valor_atual for inv in invs if inv.conta_id in automaticos}

    disponivel = reserva = caixa_investimento = beneficios = ZERO
    por_conta = []
    for conta in contas:
        saldo = saldo_de[conta.pk]
        por_conta.append({"conta": conta, "saldo": valor_exibido.get(conta.pk, saldo)})
        if conta.tipo == Conta.Tipo.RESERVA:
            reserva += saldo
        elif conta.tipo == Conta.Tipo.INVESTIMENTO:
            if conta.pk not in automaticos:  # nas automáticas, tudo já está no valor atual
                caixa_investimento += saldo - aplicado_na_conta.get(conta.pk, ZERO)
        elif conta.tipo in Conta.TIPOS_BENEFICIO:
            beneficios += saldo
        else:  # corrente, poupança, carteira
            disponivel += saldo

    aplicado = sum((i.valor_aplicado for i in invs), ZERO)
    atual = sum((i.valor_atual for i in invs), ZERO)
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