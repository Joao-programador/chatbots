"""Deterministic human handoff trigger detection, staff auto-pause, and bot reactivation."""

from dataclasses import dataclass

REACTIVATION_COMMANDS = {
    "#reativar",
    "/reativar",
    "!reativar",
    "#bot",
    "reativar bot",
}

HUMAN_REQUEST_PHRASES = [
    "falar com atendente",
    "falar com um atendente",
    "falar com uma atendente",
    "falar com humano",
    "falar com um humano",
    "atendente humano",
    "pessoa real",
    "falar com alguém",
    "falar com alguem",
    "falar com a recepção",
    "falar com a recepcao",
    "falar com a secretária",
    "falar com a secretaria",
    "passa para um atendente",
    "passa pra um atendente",
    "quero um atendente",
    "quero atendimento humano",
    "chama um atendente",
]

HUMAN_SINGLE_WORDS = {"atendente", "humano", "secretária", "secretaria", "recepcionista"}

HEALTH_URGENCY_PHRASES = [
    "muita dor",
    "dor forte",
    "dor insuportável",
    "dor insuportavel",
    "dor horrível",
    "dor horrivel",
    "dor aguda",
    "doendo muito",
    "doendo demais",
    "sangrando",
    "sangramento",
    "hemorragia",
    "muito sangue",
    "infeccionou",
    "infecção",
    "infeccao",
    "saindo pus",
    "muito inchado",
    "inchaço grave",
    "inchaco grave",
    "rosto inchado",
    "febre alta",
    "emergência",
    "emergencia",
    "urgência",
    "urgencia",
    "socorro",
    "passando mal",
]

COMPLAINT_PHRASES = [
    "reclamação",
    "reclamacao",
    "quero reclamar",
    "fazer uma reclamação",
    "péssimo atendimento",
    "pessimo atendimento",
    "atendimento horrível",
    "atendimento horrivel",
    "mal atendido",
    "mal atendida",
    "insatisfeito",
    "insatisfeita",
    "falta de respeito",
    "absurdo",
    "indignado",
    "indignada",
    "procon",
    "processar",
    "advogado",
    "dinheiro de volta",
    "estorno",
    "decepcionado",
    "decepcionada",
]

PRICE_NEGOTIATION_PHRASES = [
    "tem desconto",
    "faz um desconto",
    "dá um desconto",
    "da um desconto",
    "algum desconto",
    "desconto à vista",
    "desconto a vista",
    "desconto no pix",
    "tá muito caro",
    "ta muito caro",
    "está muito caro",
    "achei caro",
    "fazer mais barato",
    "faz mais barato",
    "preço menor",
    "menor valor",
    "cobrir orçamento",
    "cobre orçamento",
    "parcela no boleto",
    "negociar o valor",
    "negociar preço",
    "negociar preco",
]


@dataclass
class HandoffTriggerResult:
    """Result of deterministic handoff analysis."""

    triggered: bool
    reason: str | None = None
    reply: str | None = None


def is_reactivation_command(text: str) -> bool:
    """Check if the message is a command from clinic staff to reactivate the bot."""
    cleaned = text.strip().lower()
    return cleaned in REACTIVATION_COMMANDS


def detect_handoff_trigger(user_text: str) -> HandoffTriggerResult:
    """Evaluate user message against deterministic clinic handoff rules.

    Checks in priority order:
    1. Health urgency / pain / bleeding (health_urgency)
    2. Complaint / dissatisfaction (complaint)
    3. Explicit request for human agent (human_requested)
    4. Price bargaining / discount requests (price_negotiation)
    """
    normalized = user_text.strip().lower()

    # 1. Health urgency (highest priority for patient safety)
    if any(phrase in normalized for phrase in HEALTH_URGENCY_PHRASES):
        return HandoffTriggerResult(
            triggered=True,
            reason="health_urgency",
            reply=(
                "Sinto muito que você esteja passando por isso! 🚨 Como sou uma assistente virtual, "
                "não posso dar orientações médicas. Se for uma emergência grave, dor intensa ou sangramento, "
                "recomendamos procurar um pronto-atendimento imediatamente. "
                "Já acionei nossa equipe com prioridade máxima para falar com você!"
            ),
        )

    # 2. Complaint or dissatisfaction
    if any(phrase in normalized for phrase in COMPLAINT_PHRASES):
        return HandoffTriggerResult(
            triggered=True,
            reason="complaint",
            reply=(
                "Peço sinceras desculpas por qualquer transtorno ou insatisfação. "
                "Sua experiência é muito importante para nós. Estou transferindo seu atendimento "
                "agora mesmo com prioridade para nossa equipe humana resolver isso para você."
            ),
        )

    # 3. Explicit request for a human / receptionist
    if normalized in HUMAN_SINGLE_WORDS or any(phrase in normalized for phrase in HUMAN_REQUEST_PHRASES):
        return HandoffTriggerResult(
            triggered=True,
            reason="human_requested",
            reply=(
                "Compreendo perfeitamente! Já acionei nossa recepção e uma de nossas atendentes "
                "vai assumir a conversa por aqui em instantes. Por favor, aguarde um momento. 😊"
            ),
        )

    # 4. Price negotiation or discount request
    if any(phrase in normalized for phrase in PRICE_NEGOTIATION_PHRASES):
        return HandoffTriggerResult(
            triggered=True,
            reason="price_negotiation",
            reply=(
                "Entendo! Como assistente virtual, só tenho acesso aos valores padrão de tabela da clínica. "
                "Vou transferir sua conversa para nossa equipe comercial verificar se há alguma condição "
                "especial disponível para você, tudo bem?"
            ),
        )

    return HandoffTriggerResult(triggered=False)
