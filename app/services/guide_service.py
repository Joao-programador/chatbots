"""Knowledge-base service exposing project docs, live rules, roadmap timeline (Phases 1-18), and onboarding playbook."""

import html
import re
from datetime import datetime, timezone
from pathlib import Path

from app.bot.guardrails import MEDICAL_ADVICE_TRAP_PHRASES, PROMPT_INJECTION_PHRASES
from app.bot.handoff import (
    COMPLAINT_PHRASES,
    HEALTH_URGENCY_PHRASES,
    HUMAN_REQUEST_PHRASES,
    HUMAN_SINGLE_WORDS,
    PRICE_NEGOTIATION_PHRASES,
    REACTIVATION_COMMANDS,
)
from app.bot.orchestrator import MAX_HISTORY_MESSAGES, OPT_OUT_KEYWORDS
from app.config import BASE_DIR, settings
from app.llm.gemini_provider import DEFAULT_FALLBACK_CHAIN, DEFAULT_GEMINI_MODEL, TRANSIENT_STATUS_CODES

GUIDE_DOC_SPECS: list[dict[str, str | bool]] = [
    {
        "key": "state",
        "relative_path": ".planning/STATE.md",
        "title": "Estado Atual do Projeto (STATE.md)",
        "category": "Planejamento",
        "description": "Foto viva da fase atual, infraestrutura, histórico recente e próximos passos priorizados.",
    },
    {
        "key": "roadmap",
        "relative_path": ".planning/ROADMAP.md",
        "title": "Roadmap Oficial (ROADMAP.md)",
        "category": "Planejamento",
        "description": "Linha do tempo completa das fases concluídas e etapas futuras sob /gsd-python-workflow.",
    },
    {
        "key": "project",
        "relative_path": ".planning/PROJECT.md",
        "title": "Arquitetura & Lições Operacionais (PROJECT.md)",
        "category": "Arquitetura",
        "description": "Stack tecnológica, mapa de arquivos, guardrails clínicos e lições da Meta Cloud API e Supabase.",
    },
    {
        "key": "readme",
        "relative_path": "README.md",
        "title": "Manual Geral do Repositório (README.md)",
        "category": "Geral",
        "description": "Visão comercial, modelo de agência, instalação local e catálogo de rotas HTTP.",
    },
    {
        "key": "gemini",
        "relative_path": "GEMINI.md",
        "title": "Regras do Workspace & GSD (GEMINI.md)",
        "category": "Workflow",
        "description": "Instruções automáticas lidas no início de novas conversas no projeto.",
    },
    {
        "key": "onboarding",
        "relative_path": "docs/ONBOARDING_CHECKLIST.md",
        "title": "Manual de Onboarding de Clínicas (SOP)",
        "category": "Operação",
        "description": "Passo a passo completo para implantar novas clínicas, configurar Meta +55 e treinar a recepção.",
    },
    {
        "key": "env_example",
        "relative_path": ".env.example",
        "title": "Modelo de Variáveis de Ambiente (.env.example)",
        "category": "Infraestrutura",
        "description": "Template seguro de variáveis necessárias para rodar local ou no Render (sem segredos).",
    },
    {
        "key": "security_audit",
        "relative_path": ".planning/SECURITY_AUDIT.md",
        "title": "Auditoria de Segurança (SECURITY_AUDIT.md)",
        "category": "Segurança (Local)",
        "description": "Mapeamento dos 20 achados de segurança e modelo de ameaças antes da Fase 13 (visível somente local).",
        "local_only": True,
    },
    {
        "key": "security_fixes",
        "relative_path": ".planning/SECURITY_FIXES.md",
        "title": "Plano de Correções SEC-01 a SEC-18 (SECURITY_FIXES.md)",
        "category": "Segurança (Local)",
        "description": "Roteiro passo a passo das correções de segurança e suíte adversarial associada (visível somente local).",
        "local_only": True,
    },
    {
        "key": "auth_tenancy",
        "relative_path": ".planning/AUTH_TENANCY_DESIGN.md",
        "title": "Arquitetura de Auth & Multi-Tenancy (AUTH_TENANCY_DESIGN.md)",
        "category": "Segurança (Local)",
        "description": "Especificação dos papéis agency_admin / clinic_operator, sessões e isolamento por clínica (visível somente local).",
        "local_only": True,
    },
]

_DOC_SPEC_BY_KEY: dict[str, dict[str, str | bool]] = {spec["key"]: spec for spec in GUIDE_DOC_SPECS}
_TABLE_ALIGN_RE = re.compile(r"^[\s|:\-]+$")
_ORDERED_LIST_RE = re.compile(r"^\d+\.\s+(.*)$")
_HEADING_RE = re.compile(r"^(#{1,4})\s+(.*)$")
_FENCE_RE = re.compile(r"^```([a-zA-Z0-9_+-]*)\s*$")


def _is_safe_href(url: str) -> bool:
    """Allow only safe HTTP(S), relative root, or anchor URLs in rendered markdown links."""
    cleaned = url.strip()
    lowered = cleaned.lower()
    if lowered.startswith(("https://", "http://", "/", "#")):
        return True
    return False


def _render_inline_markdown(text: str) -> str:
    """Render inline markdown safely with strict XSS escaping and link URL sanitization."""
    escaped = html.escape(text, quote=True)
    code_tokens: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        code_tokens.append(f"<code>{match.group(1)}</code>")
        return f"\x00CODE{len(code_tokens) - 1}\x00"

    escaped = re.sub(r"`([^`]+)`", _stash_code, escaped)

    def _replace_link(match: re.Match[str]) -> str:
        label = match.group(1)
        raw_url = html.unescape(match.group(2)).strip()
        if _is_safe_href(raw_url):
            safe_url = html.escape(raw_url, quote=True)
            is_external = raw_url.lower().startswith(("http://", "https://"))
            attrs = ' target="_blank" rel="noopener noreferrer"' if is_external else ""
            return f'<a href="{safe_url}"{attrs}>{label}</a>'
        return f'<span class="guide-blocked-link">{label}</span>'

    escaped = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", _replace_link, escaped)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", escaped)

    for idx, snippet in enumerate(code_tokens):
        escaped = escaped.replace(f"\x00CODE{idx}\x00", snippet)
    return escaped


def _split_table_cells(line: str) -> list[str]:
    """Split a markdown table row into trimmed cell strings."""
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_table_header(lines: list[str], idx: int) -> bool:
    """Return True when line `idx` and `idx + 1` form a valid markdown table header."""
    if idx + 1 >= len(lines):
        return False
    cur = lines[idx].strip()
    nxt = lines[idx + 1].strip()
    return "|" in cur and "|" in nxt and bool(_TABLE_ALIGN_RE.match(nxt))


def render_markdown_safe(markdown_text: str) -> str:
    """Convert markdown text to clean, XSS-safe HTML without third-party dependencies."""
    lines = (markdown_text or "").replace("\r\n", "\n").split("\n")
    out: list[str] = []
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx]
        stripped = line.strip()

        if not stripped:
            idx += 1
            continue

        # 1. Fenced code block
        fence_match = _FENCE_RE.match(stripped)
        if fence_match:
            lang = html.escape(fence_match.group(1) or "text", quote=True)
            code_lines: list[str] = []
            idx += 1
            while idx < total and not lines[idx].strip().startswith("```"):
                code_lines.append(html.escape(lines[idx], quote=False))
                idx += 1
            if idx < total:
                idx += 1
            body = "\n".join(code_lines)
            out.append(f'<pre data-lang="{lang}"><code>{body}</code></pre>')
            continue

        # 2. Horizontal rule
        if stripped in {"---", "***", "___"}:
            out.append("<hr>")
            idx += 1
            continue

        # 3. Headings
        heading_match = _HEADING_RE.match(stripped)
        if heading_match:
            level = len(heading_match.group(1))
            content = _render_inline_markdown(heading_match.group(2).strip())
            out.append(f"<h{level}>{content}</h{level}>")
            idx += 1
            continue

        # 4. Blockquote
        if stripped.startswith(">"):
            quote_lines: list[str] = []
            while idx < total and lines[idx].strip().startswith(">"):
                quote_lines.append(_render_inline_markdown(lines[idx].strip().lstrip(">").strip()))
                idx += 1
            out.append(f"<blockquote>{'<br>'.join(quote_lines)}</blockquote>")
            continue

        # 5. Markdown table
        if _is_table_header(lines, idx):
            headers = [_render_inline_markdown(c) for c in _split_table_cells(lines[idx])]
            idx += 2
            rows_html: list[str] = []
            while idx < total and "|" in lines[idx] and lines[idx].strip():
                cells = _split_table_cells(lines[idx])
                padded = cells + [""] * max(0, len(headers) - len(cells))
                tds = "".join(f"<td>{_render_inline_markdown(c)}</td>" for c in padded[: len(headers)])
                rows_html.append(f"<tr>{tds}</tr>")
                idx += 1
            ths = "".join(f"<th>{h}</th>" for h in headers)
            out.append(
                '<div class="guide-table-wrap"><table>'
                f"<thead><tr>{ths}</tr></thead>"
                f"<tbody>{''.join(rows_html)}</tbody>"
                "</table></div>"
            )
            continue

        # 6. Unordered list (supports [x] / [ ] checkboxes)
        if stripped.startswith(("- ", "* ")):
            items: list[str] = []
            while idx < total:
                cur_stripped = lines[idx].strip()
                if not cur_stripped.startswith(("- ", "* ")):
                    break
                raw_item = cur_stripped[2:].strip()
                if raw_item.startswith("[x] ") or raw_item.startswith("[X] "):
                    label = _render_inline_markdown(raw_item[4:].strip())
                    items.append(
                        '<li class="guide-task-item">'
                        '<span class="guide-check guide-check-done" aria-label="Concluído">&#10003;</span>'
                        f"<span>{label}</span></li>"
                    )
                elif raw_item.startswith("[ ] "):
                    label = _render_inline_markdown(raw_item[4:].strip())
                    items.append(
                        '<li class="guide-task-item">'
                        '<span class="guide-check guide-check-pending" aria-label="Pendente">&#9675;</span>'
                        f"<span>{label}</span></li>"
                    )
                else:
                    items.append(f"<li>{_render_inline_markdown(raw_item)}</li>")
                idx += 1
            out.append(f"<ul>{''.join(items)}</ul>")
            continue

        # 7. Ordered list
        if _ORDERED_LIST_RE.match(stripped):
            items = []
            while idx < total:
                cur_match = _ORDERED_LIST_RE.match(lines[idx].strip())
                if not cur_match:
                    break
                items.append(f"<li>{_render_inline_markdown(cur_match.group(1).strip())}</li>")
                idx += 1
            out.append(f"<ol>{''.join(items)}</ol>")
            continue

        # 8. Paragraph
        para_lines: list[str] = []
        while idx < total:
            cur = lines[idx].strip()
            if (
                not cur
                or _FENCE_RE.match(cur)
                or cur in {"---", "***", "___"}
                or _HEADING_RE.match(cur)
                or cur.startswith((">", "- ", "* "))
                or _ORDERED_LIST_RE.match(cur)
                or _is_table_header(lines, idx)
            ):
                break
            para_lines.append(_render_inline_markdown(cur))
            idx += 1
        out.append(f"<p>{' '.join(para_lines)}</p>")

    return "\n".join(out)


def _resolve_whitelisted_path(relative_path: str) -> Path:
    """Resolve a whitelisted doc path strictly within BASE_DIR and never allow .env."""
    root = BASE_DIR.resolve()
    target = (root / relative_path).resolve()
    if root not in target.parents and target != root:
        raise ValueError("Path outside project root is forbidden.")
    if target.name == ".env" or target.name.endswith(".env"):
        raise ValueError("Direct reading of .env files is forbidden.")
    return target


def list_guide_documents() -> list[dict]:
    """Return metadata for all whitelisted project documentation files (hiding local_only docs in production)."""
    docs: list[dict] = []
    is_prod = settings.environment == "production"
    for spec in GUIDE_DOC_SPECS:
        is_local_only = bool(spec.get("local_only", False))
        path = _resolve_whitelisted_path(str(spec["relative_path"]))
        exists = path.is_file()
        if is_local_only and (is_prod or not exists):
            continue

        line_count = 0
        size_kb = 0.0
        updated_at_str = "-"
        if exists:
            content = path.read_text(encoding="utf-8")
            line_count = len(content.splitlines())
            stat = path.stat()
            size_kb = round(stat.st_size / 1024, 1)
            updated_dt = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).astimezone()
            updated_at_str = updated_dt.strftime("%d/%m/%Y %H:%M")

        docs.append(
            {
                **spec,
                "local_only": is_local_only,
                "exists": exists,
                "line_count": line_count,
                "size_kb": size_kb,
                "updated_at_str": updated_at_str,
            }
        )
    return docs


def load_guide_document(doc_key: str) -> dict:
    """Load and render a whitelisted documentation file into XSS-safe HTML.

    Raises:
        KeyError: When `doc_key` is not in the explicit whitelist or blocked in production.
        FileNotFoundError: When the whitelisted file does not exist on disk.
    """
    spec = _DOC_SPEC_BY_KEY.get(doc_key)
    if spec is None:
        raise KeyError(f"Unknown guide document key: {doc_key}")

    is_local_only = bool(spec.get("local_only", False))
    if is_local_only and settings.environment == "production":
        raise KeyError(f"Local-only document is blocked in production: {doc_key}")

    path = _resolve_whitelisted_path(str(spec["relative_path"]))
    if not path.is_file():
        raise FileNotFoundError(f"Document not found at: {spec['relative_path']}")

    raw_content = path.read_text(encoding="utf-8")
    stat = path.stat()
    updated_dt = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).astimezone()

    markdown_source = raw_content
    if doc_key == "env_example":
        markdown_source = f"```ini\n{raw_content.strip()}\n```"

    return {
        **spec,
        "local_only": is_local_only,
        "exists": True,
        "line_count": len(raw_content.splitlines()),
        "size_kb": round(stat.st_size / 1024, 1),
        "updated_at_str": updated_dt.strftime("%d/%m/%Y %H:%M"),
        "raw_content": raw_content,
        "rendered_html": render_markdown_safe(markdown_source),
    }


def _secret_status_preview(value: str, *, hide_value: bool = True, suffix_only: bool = False) -> str:
    """Return a non-secret display summary for environment variable status checks."""
    cleaned = (value or "").strip()
    if not cleaned:
        return "Não configurada"
    if suffix_only:
        return f"Configurada (final {cleaned[-4:]})" if len(cleaned) >= 4 else "Configurada"
    if hide_value:
        return "Configurada (oculta)"
    return cleaned


def build_live_rules_snapshot() -> dict:
    """Inspect real guardrails, handoff rules, runtime settings, routes, and lessons directly from code."""
    pipeline_steps = [
        {
            "step": "1",
            "title": "Webhook Meta Cloud API",
            "detail": "Meta envia POST /webhook/meta (texto, botão interativo, áudio ou status de entrega).",
        },
        {
            "step": "2",
            "title": "Roteamento Multi-Clínica",
            "detail": "Identifica a clínica pelo phone_number_id recebido no banco (fallback para clínica padrão).",
        },
        {
            "step": "3",
            "title": "Pausa da Recepção (fromMe)",
            "detail": "Se a equipe responder no WhatsApp da clínica, o bot pausa sozinho até receber #reativar.",
        },
        {
            "step": "4",
            "title": "Debouncer (2 segundos)",
            "detail": "Agrupa mensagens picadas em rajada no buffer isolado por clínica e telefone.",
        },
        {
            "step": "5",
            "title": "Idempotência & Anti-Spam",
            "detail": "Ignora wamid duplicado no banco e aplica limite deslizante de 20 req/60s por contato.",
        },
        {
            "step": "6",
            "title": "Guardrails Determinísticos de Entrada",
            "detail": "Barra prescrições médicas, diagnósticos, garantias de cura e Prompt Injection antes da IA.",
        },
        {
            "step": "7",
            "title": "Agenda Real + IA Gemini",
            "detail": "Consulta horários livres reais (Google Calendar ou Agenda Interna/Testes) e exige JSON estrito (BotResponse + BookingRequest).",
        },
        {
            "step": "8",
            "title": "Trava Anti-Alucinação (Preço e Horário)",
            "detail": "Inspeciona cada R$ e cada slot sugerido; bloqueia valores ou horários inventados fora do cadastro/agenda.",
        },
        {
            "step": "9",
            "title": "Persistência, Pré-Agendamento & Alertas",
            "detail": "Salva no banco, cria pré-agendamento para confirmação da recepção e dispara alertas/lembretes via Meta Template (131047).",
        },
    ]

    guardrail_groups = [
        {
            "id": "price_guardrail",
            "title": "Trava Matemática Anti-Alucinação de Preços",
            "badge": "Saída Pós-LLM",
            "tone": "emerald",
            "source_file": "app/bot/guardrails.py",
            "summary": (
                "Extrai valores em R$ da resposta da IA e compara com os preços numéricos cadastrados na clínica. "
                "Qualquer valor inventado ou procedimento marcado como 'Sob avaliação' (price: null) é bloqueado."
            ),
            "items": [
                "Regex inspeciona padrões R$ X, XX,XX e X.XXX,XX na resposta antes do envio.",
                "Se o número não bater exatamente com a tabela oficial, substitui pela resposta segura de avaliação.",
            ],
        },
        {
            "id": "medical_trap",
            "title": "Bloqueio de Diagnóstico, Receita e Garantia",
            "badge": f"{len(MEDICAL_ADVICE_TRAP_PHRASES)} termos",
            "tone": "rose",
            "source_file": "app/bot/guardrails.py",
            "summary": "Bloqueio pré-LLM conforme regras do CFO/CFM. Não receita remédios nem avalia sintomas.",
            "items": list(MEDICAL_ADVICE_TRAP_PHRASES),
        },
        {
            "id": "prompt_injection",
            "title": "Blindagem Anti-Prompt Injection / Jailbreak",
            "badge": f"{len(PROMPT_INJECTION_PHRASES)} termos",
            "tone": "amber",
            "source_file": "app/bot/guardrails.py",
            "summary": "Impede vazamento de prompt de sistema, chaves de API ou troca de persona do bot.",
            "items": list(PROMPT_INJECTION_PHRASES),
        },
        {
            "id": "handoff_urgency",
            "title": "Transbordo Prioridade 1: Dor / Urgência / Sangramento",
            "badge": f"{len(HEALTH_URGENCY_PHRASES)} termos",
            "tone": "rose",
            "source_file": "app/bot/handoff.py",
            "summary": "Orienta pronto-atendimento, pausa o bot (status='human') e registra motivo health_urgency.",
            "items": list(HEALTH_URGENCY_PHRASES),
        },
        {
            "id": "handoff_complaint",
            "title": "Transbordo Prioridade 2: Reclamação / Procon",
            "badge": f"{len(COMPLAINT_PHRASES)} termos",
            "tone": "amber",
            "source_file": "app/bot/handoff.py",
            "summary": "Pede desculpas formais, pausa atendimento automático e transfere para equipe humana.",
            "items": list(COMPLAINT_PHRASES),
        },
        {
            "id": "handoff_human",
            "title": "Transbordo Prioridade 3: Pedido de Humano",
            "badge": f"{len(HUMAN_REQUEST_PHRASES) + len(HUMAN_SINGLE_WORDS)} termos",
            "tone": "sky",
            "source_file": "app/bot/handoff.py",
            "summary": "Detecta frases ou palavras isoladas pedindo atendente, recepção ou secretária.",
            "items": sorted(HUMAN_SINGLE_WORDS) + list(HUMAN_REQUEST_PHRASES),
        },
        {
            "id": "handoff_discount",
            "title": "Transbordo Prioridade 4: Negociação / Desconto",
            "badge": f"{len(PRICE_NEGOTIATION_PHRASES)} termos",
            "tone": "amber",
            "source_file": "app/bot/handoff.py",
            "summary": "Bot só conhece tabela padrão; pedidos de desconto pausam e vão para o comercial.",
            "items": list(PRICE_NEGOTIATION_PHRASES),
        },
        {
            "id": "reactivation_optout",
            "title": "Comandos de Reativação & Opt-Out (LGPD)",
            "badge": f"{len(REACTIVATION_COMMANDS) + len(OPT_OUT_KEYWORDS)} comandos",
            "tone": "emerald",
            "source_file": "app/bot/handoff.py / orchestrator.py",
            "summary": "Reativam bot pausado por transbordo/fromMe ou encerram conversa a pedido do paciente.",
            "items": [f"Reativar: {', '.join(sorted(REACTIVATION_COMMANDS))}", f"Opt-out: {', '.join(sorted(OPT_OUT_KEYWORDS))}"],
        },
    ]

    runtime_config = {
        "environment": settings.environment,
        "active_client": settings.active_client,
        "llm_provider": settings.llm_provider,
        "gemini_model": settings.gemini_model,
        "gemini_default_model_const": DEFAULT_GEMINI_MODEL,
        "gemini_fallback_chain": settings.gemini_fallback_list or DEFAULT_FALLBACK_CHAIN,
        "gemini_thinking_level": settings.gemini_thinking_level,
        "gemini_max_retries": settings.gemini_max_retries,
        "gemini_timeout_seconds": settings.gemini_timeout_seconds,
        "transient_http_codes": sorted(TRANSIENT_STATUS_CODES),
        "whatsapp_provider": settings.whatsapp_provider,
        "meta_api_version": settings.meta_api_version,
        "max_history_messages": MAX_HISTORY_MESSAGES,
        "rate_limit_rule": "20 req / 60s por telefone",
        "debounce_seconds": 2.0,
    }

    env_vars_status = [
        {
            "name": "ENVIRONMENT",
            "category": "Geral",
            "configured": bool(settings.environment),
            "safe_preview": settings.environment,
            "purpose": "Define modo development, production ou test.",
        },
        {
            "name": "DATABASE_URL",
            "category": "Banco",
            "configured": bool(settings.database_url),
            "safe_preview": "Configurada (oculta)" if "://" in settings.database_url else settings.database_url,
            "purpose": "URI do PostgreSQL (Supabase Session Pooler IPv4 :5432 em produção) ou SQLite local.",
        },
        {
            "name": "LLM_PROVIDER",
            "category": "IA",
            "configured": bool(settings.llm_provider),
            "safe_preview": settings.llm_provider,
            "purpose": "Provedor ativo de IA (gemini ou mock em testes).",
        },
        {
            "name": "GEMINI_API_KEY",
            "category": "IA",
            "configured": bool(settings.gemini_api_key and settings.gemini_api_key != "coloque_sua_chave_aqui"),
            "safe_preview": _secret_status_preview(
                "" if settings.gemini_api_key == "coloque_sua_chave_aqui" else settings.gemini_api_key
            ),
            "purpose": "Chave da API do Google AI Studio.",
        },
        {
            "name": "GEMINI_MODEL",
            "category": "IA",
            "configured": bool(settings.gemini_model),
            "safe_preview": settings.gemini_model,
            "purpose": "Modelo principal do bot (padrão gemini-4-hydrogen).",
        },
        {
            "name": "GEMINI_FALLBACK_MODELS",
            "category": "IA",
            "configured": bool(settings.gemini_fallback_models),
            "safe_preview": settings.gemini_fallback_models,
            "purpose": "Cadeia ordenada de modelos reserva para erros 429/503.",
        },
        {
            "name": "WHATSAPP_PROVIDER",
            "category": "WhatsApp",
            "configured": bool(settings.whatsapp_provider),
            "safe_preview": settings.whatsapp_provider,
            "purpose": "Modo de seleção de gateway (auto, meta, evolution ou mock).",
        },
        {
            "name": "META_ACCESS_TOKEN",
            "category": "Meta",
            "configured": bool(settings.meta_access_token),
            "safe_preview": _secret_status_preview(settings.meta_access_token),
            "purpose": "Token Permanente de Usuário do Sistema no Meta Business Suite.",
        },
        {
            "name": "META_PHONE_NUMBER_ID",
            "category": "Meta",
            "configured": bool(settings.meta_phone_number_id),
            "safe_preview": _secret_status_preview(settings.meta_phone_number_id, suffix_only=True),
            "purpose": "ID do número brasileiro padrão (+55) na Meta Cloud API.",
        },
        {
            "name": "META_WABA_ID",
            "category": "Meta",
            "configured": bool(settings.meta_waba_id),
            "safe_preview": _secret_status_preview(settings.meta_waba_id, suffix_only=True),
            "purpose": "ID da Conta do WhatsApp Business (WABA) associada.",
        },
        {
            "name": "META_VERIFY_TOKEN",
            "category": "Meta",
            "configured": bool(settings.meta_verify_token),
            "safe_preview": _secret_status_preview(settings.meta_verify_token),
            "purpose": "Senha validada pelo desafio GET /webhook/meta da Meta.",
        },
        {
            "name": "META_APP_SECRET",
            "category": "Segurança",
            "configured": bool(settings.meta_app_secret),
            "safe_preview": _secret_status_preview(settings.meta_app_secret),
            "purpose": "Obrigatória em POST /webhook/meta (fail-closed) para validar HMAC X-Hub-Signature-256.",
        },
        {
            "name": "META_HANDOFF_TEMPLATE_NAME",
            "category": "Meta Templates",
            "configured": bool(settings.meta_handoff_template_name),
            "safe_preview": settings.meta_handoff_template_name or "Não configurado",
            "purpose": "Template UTILITY padrão para alertas de transbordo fora da janela de 24h (erro 131047).",
        },
        {
            "name": "META_LEAD_TEMPLATE_NAME",
            "category": "Meta Templates",
            "configured": bool(settings.meta_lead_template_name),
            "safe_preview": settings.meta_lead_template_name or "Não configurado",
            "purpose": "Template UTILITY padrão para alertas de novo lead qualificado fora da janela de 24h (erro 131047).",
        },
        {
            "name": "META_BOOKING_CONFIRMATION_TEMPLATE_NAME",
            "category": "Meta Templates",
            "configured": bool(settings.meta_booking_confirmation_template_name),
            "safe_preview": settings.meta_booking_confirmation_template_name or "Não configurado",
            "purpose": "Template UTILITY para confirmação de consulta ao paciente fora da janela de 24h.",
        },
        {
            "name": "META_REMINDER_TEMPLATE_NAME",
            "category": "Meta Templates",
            "configured": bool(settings.meta_reminder_template_name),
            "safe_preview": settings.meta_reminder_template_name or "Não configurado",
            "purpose": "Template UTILITY para lembretes automáticos 24h e 2h antes da consulta.",
        },
        {
            "name": "META_TEMPLATE_LANGUAGE",
            "category": "Meta Templates",
            "configured": bool(settings.meta_template_language),
            "safe_preview": settings.meta_template_language or "pt_BR",
            "purpose": "Idioma padrão dos Message Templates cadastrados no Meta Business Manager.",
        },
        {
            "name": "GOOGLE_SERVICE_ACCOUNT_JSON",
            "category": "Agenda Google",
            "configured": bool(settings.google_service_account_json or settings.google_service_account_file),
            "safe_preview": _secret_status_preview(settings.google_service_account_json or settings.google_service_account_file),
            "purpose": "Credencial Service Account da agência para ler/gravar agendas Google compartilhadas pelas clínicas.",
        },
        {
            "name": "REMINDER_SCHEDULER_ENABLED",
            "category": "Agenda Google",
            "configured": True,
            "safe_preview": f"{settings.reminder_scheduler_enabled} ({settings.reminder_poll_interval_seconds}s)",
            "purpose": "Ativa o loop interno periódico de sincronização e lembretes 24h/2h (complementado por POST /admin/reminders/run).",
        },
        {
            "name": "WEBHOOK_SECRET",
            "category": "Segurança",
            "configured": bool(settings.webhook_secret),
            "safe_preview": _secret_status_preview(settings.webhook_secret),
            "purpose": "Protege POST /webhook/evolution via cabeçalho X-Webhook-Secret.",
        },
        {
            "name": "ADMIN_DEBUG_TOKEN",
            "category": "Segurança",
            "configured": bool(settings.admin_debug_token),
            "safe_preview": _secret_status_preview(settings.admin_debug_token),
            "purpose": "Autoriza automações em GET /admin/meta-debug e POST /admin/lgpd-cleanup via X-Admin-Token.",
        },
        {
            "name": "ACTIVE_CLIENT",
            "category": "Multi-Clínica",
            "configured": bool(settings.active_client),
            "safe_preview": settings.active_client,
            "purpose": "Slug padrão da clínica inicial (seed em clients/*.yaml).",
        },
    ]

    routes_catalog = [
        {"method": "GET / POST", "path": "/login e /logout", "auth": "Pública / Sessão + CSRF", "desc": "Login via scrypt + cookie HttpOnly e encerramento revogado no banco."},
        {"method": "GET", "path": "/", "auth": "Autenticada (Sessão)", "desc": "Painel operacional isolado por papel (agency_admin vs clinic_operator)."},
        {"method": "GET", "path": "/health", "auth": "Pública", "desc": "Healthcheck leve ({'status': 'ok'} em produção)."},
        {"method": "GET", "path": "/dashboard/overview", "auth": "Autenticada (Escopo Tenant)", "desc": "Parcial HTMX de saúde do sistema e KPIs escopados por clínica."},
        {"method": "GET", "path": "/dashboard/conversations", "auth": "Autenticada (Escopo Tenant)", "desc": "Parcial HTMX com fila priorizando transbordos humanos."},
        {"method": "GET", "path": "/dashboard/conversations/{id}", "auth": "Autenticada (Escopo Tenant)", "desc": "Histórico completo do contato e dados do lead (404 cross-tenant)."},
        {"method": "POST", "path": "/dashboard/conversations/{id}/reactivate", "auth": "Autenticada + CSRF", "desc": "Devolve conversa pausada para atendimento automático do bot."},
        {"method": "POST", "path": "/dashboard/conversations/{id}/reset-context", "auth": "Autenticada + CSRF", "desc": "Zera memória de contexto da IA preservando auditoria e opted_out."},
        {"method": "GET / POST", "path": "/dashboard/appointments*", "auth": "Autenticada (Escopo Tenant) + CSRF", "desc": "Fila de pré-agendamentos, confirmação com envio WhatsApp, Agenda de Testes e sync Google."},
        {"method": "POST", "path": "/admin/reminders/run", "auth": "X-Admin-Token / Admin + CSRF", "desc": "Sincroniza eventos manuais e dispara lembretes vencidos (24h/2h) para cron externo."},
        {"method": "GET / POST", "path": "/dashboard/clinics*", "auth": "Admin Agência + CSRF", "desc": "CRUD completo de clínicas no banco, ativação, padrão e seletor dinâmico."},
        {"method": "GET / POST", "path": "/admin/users*", "auth": "Admin Agência + CSRF", "desc": "Criação e ativação/bloqueio de operadores de clínica e administradores."},
        {"method": "GET", "path": "/dashboard/guide", "auth": "Admin Agência", "desc": "Central de Conhecimento, regras ao vivo, timeline 1-18 e playbook."},
        {"method": "GET", "path": "/dashboard/guide/doc/{doc_key}", "auth": "Admin Agência + Whitelist", "desc": "Leitor seguro de Markdown dos arquivos documentais do projeto."},
        {"method": "POST", "path": "/chat e /chat/reset", "auth": "Autenticada + CSRF", "desc": "Simulador Sandbox isolado (web_<slug>:u<id>:<suffix>)."},
        {"method": "GET", "path": "/leads e /leads/export.csv", "auth": "Autenticada (Escopo Tenant)", "desc": "Tabela de leads qualificados e CSV seguro contra formula injection."},
        {"method": "GET", "path": "/metrics e /api/metrics", "auth": "Autenticada (Escopo Tenant)", "desc": "KPIs consolidados escopados por papel em JSON."},
        {"method": "GET / POST", "path": "/webhook/meta", "auth": "Verify Token + HMAC Obrigatório", "desc": "Handshake e recebimento oficial de mensagens, áudios e status da Meta."},
        {"method": "GET", "path": "/admin/meta-debug", "auth": "X-Admin-Token / Admin Agência", "desc": "Últimos 25 eventos Meta mascarados em memória sem texto clínico."},
        {"method": "POST", "path": "/admin/lgpd-cleanup", "auth": "X-Admin-Token / Admin + CSRF", "desc": "Expurgo LGPD de registros mais antigos que LGPD_RETENTION_DAYS."},
        {"method": "POST", "path": "/webhook/evolution", "auth": "X-Webhook-Secret (desativado em Meta)", "desc": "Webhook alternativo para Evolution API v2."},
    ]

    troubleshooting_cards = [
        {
            "code": "Meta Erro 190",
            "title": "Token Temporário Expirado",
            "cause": "O token da tela inicial do painel da Meta expira em ~1 a 2 horas.",
            "fix": "Gerar Token Permanente de Usuário do Sistema (Admin, validade Nunca, escopos whatsapp_business_messaging e whatsapp_business_management).",
        },
        {
            "code": "Meta Erro 130497",
            "title": "País Restrito (+1 EUA -> +55 BR)",
            "cause": "Portfólios novos usando o número de teste americano +1 (555) são bloqueados ao responder números do Brasil.",
            "fix": "Cadastrar chip brasileiro real (+55) na conta do WhatsApp (WABA) e atualizar o META_PHONE_NUMBER_ID.",
        },
        {
            "code": "subscribed_apps",
            "title": "Meta Registra Evento mas Não Chama o Render",
            "cause": "Nova WABA criada não vinculou o aplicativo Bot Clinica como assinante oficial.",
            "fix": "Atribuir a conta ao Usuário do Sistema com Controle total e chamar POST /v21.0/{WABA_ID}/subscribed_apps.",
        },
        {
            "code": "Meta Erro 131030 / 131047",
            "title": "9º Dígito Sandbox & Janela de 24h",
            "cause": "131030 ocorre em divergência do 9 no Brasil. 131047 ocorre após 24h sem mensagem do destinatário (comum na recepção).",
            "fix": "Ambos são tratados no MetaCloudGateway: 131030 alterna o 9º dígito; 131047 dispara fallback automático para Message Template aprovado (Fase 14).",
        },
        {
            "code": "Supabase Pooler IPv4",
            "title": "Banco em Nuvem & Pausa 7 Dias",
            "cause": "Render Free não alcança conexão direta IPv6 do Supabase; PostgreSQL Free do Render expira em 30 dias.",
            "fix": "Usar Session Pooler (*.pooler.supabase.com:5432) com usuário postgres.<ref> e senha sem caracteres especiais; projetos Free pausam após 7 dias sem consultas.",
        },
        {
            "code": "Render Free Cold Start",
            "title": "Primeira Requisição Lenta (~50s)",
            "cause": "Plano gratuito do Render hiberna o container após 15 minutos sem tráfego HTTP.",
            "fix": "Comportamento normal no plano gratuito; para múltiplos clientes ativos, evoluir para Render Starter (Fase 16).",
        },
        {
            "code": "Google Calendar & Cron",
            "title": "Eventos Manuais & Lembretes 24h/2h",
            "cause": "Eventos criados direto no Google Calendar precisam conter telefone do paciente para receber lembrete (ex.: Tel: 11999998888) e o Render Free hiberna sem tráfego.",
            "fix": "Compartilhe a agenda com o e-mail da Service Account (permissão Alterar eventos), inclua 'Tel: DDDNúmero' na descrição e configure um cron externo a cada 10–15 min chamando POST /admin/reminders/run com X-Admin-Token.",
        },
    ]

    return {
        "pipeline_steps": pipeline_steps,
        "guardrail_groups": guardrail_groups,
        "runtime_config": runtime_config,
        "env_vars_status": env_vars_status,
        "routes_catalog": routes_catalog,
        "troubleshooting_cards": troubleshooting_cards,
    }


def build_roadmap_timeline() -> dict:
    """Return the structured visual timeline covering Phases 1 through 18 (past, present, and scale)."""
    eras = [
        {
            "id": "era-1",
            "title": "Era 1 — Fundação & Segurança Clínica",
            "subtitle": "Fases 1 a 5 • Núcleo de IA, banco de dados, transbordo humano e blindagem matemática",
            "phases": [
                {
                    "number": 1,
                    "title": "Esqueleto do Projeto & Painel Base",
                    "status": "done",
                    "priority": "Concluída",
                    "summary": "Estrutura modular Python + FastAPI, settings tipadas e primeiros testes automatizados.",
                    "business_value": "Base limpa sem dependência de Node.js, pronta para evoluir rápido.",
                    "deliverables": [
                        "Ambiente venv, .gitignore seguro e Pydantic Settings (app/config.py)",
                        "Servidor FastAPI com /health e dashboard inicial HTMX + Tailwind CDN",
                        "Suíte inicial pytest e linter ruff configurados",
                    ],
                    "files_or_routes": ["app/config.py", "app/main.py", "GET /health"],
                },
                {
                    "number": 2,
                    "title": "Cérebro IA, YAML & Prompt Blindado",
                    "status": "done",
                    "priority": "Concluída",
                    "summary": "Orquestrador de atendimento lendo dados reais da clínica com saída JSON estruturada.",
                    "business_value": "Permite adaptar o bot para clínicas diferentes via configuração estruturada.",
                    "deliverables": [
                        "Interface LLMProvider, MockLLMProvider e GeminiProvider",
                        "Validador de clínica YAML (app/bot/clinic_config.py) e builder de prompt",
                        "Simulador web interativo via HTMX (POST /chat e /chat/reset)",
                    ],
                    "files_or_routes": ["app/bot/prompt_builder.py", "app/bot/orchestrator.py", "POST /chat"],
                },
                {
                    "number": 3,
                    "title": "Banco de Dados, Leads & LGPD",
                    "status": "done",
                    "priority": "Concluída",
                    "summary": "Persistência de conversas, mensagens e qualificação progressiva de leads com CSV Excel.",
                    "business_value": "Garante histórico auditável e entrega planilha pronta de contatos para a clínica.",
                    "deliverables": [
                        "Modelos SQLAlchemy Conversation, Message e Lead",
                        "Idempotência por external_message_id e mascaramento LGPD em logs",
                        "Exportação CSV com BOM UTF-8 (GET /leads/export.csv)",
                    ],
                    "files_or_routes": ["app/db/models.py", "app/db/repository.py", "GET /leads/export.csv"],
                },
                {
                    "number": 4,
                    "title": "Transbordo Humano & Pausa Automática",
                    "status": "done",
                    "priority": "Concluída",
                    "summary": "Regras determinísticas de transbordo e detecção da equipe assumindo no WhatsApp.",
                    "business_value": "O bot nunca atrapalha a recepcionista e transfere urgências na hora.",
                    "deliverables": [
                        "Detector determinístico: dor/urgência, reclamação, atendente e desconto",
                        "Pausa automática em intervenção fromMe=True e comando #reativar",
                        "Atalhos interativos de teste no simulador web",
                    ],
                    "files_or_routes": ["app/bot/handoff.py", "app/bot/orchestrator.py"],
                },
                {
                    "number": 5,
                    "title": "Guardrails Matemáticos & 22 Cenários Eval",
                    "status": "done",
                    "priority": "Concluída",
                    "summary": "Trava anti-alucinação de preços, bloqueio médico CFO/CFM, áudio e suíte de avaliação.",
                    "business_value": "Blindagem jurídica e comercial contra preços inventados ou prescrições.",
                    "deliverables": [
                        "Trava determinística enforce_price_guardrail bloqueando R$ fora da tabela",
                        "Bloqueio de diagnósticos, receitas médicas e Prompt Injection",
                        "22 cenários clínicos validados em tests/test_evaluation_suite.py",
                    ],
                    "files_or_routes": ["app/bot/guardrails.py", "tests/test_evaluation_suite.py"],
                },
            ],
        },
        {
            "id": "era-2",
            "title": "Era 2 — WhatsApp Real, Nuvem & Produção Oficial",
            "subtitle": "Fases 6 a 9 • Conexão WhatsApp, deploy Render/Supabase, hardening e API Oficial da Meta",
            "phases": [
                {
                    "number": 6,
                    "title": "Conector WhatsApp, Áudio & Debouncer",
                    "status": "done",
                    "priority": "Concluída",
                    "summary": "Abstração WhatsAppGateway, debouncer de 2s para rajadas e transcrição de áudio.",
                    "business_value": "Pacientes podem mandar vários áudios ou mensagens picadas sem resposta duplicada.",
                    "deliverables": [
                        "Contrato abstrato WhatsAppGateway desacoplado da regra de negócio",
                        "MessageDebouncer assíncrono de 2s e suporte a áudios ogg/opus",
                        "Conector inicial Evolution API v2 (POST /webhook/evolution)",
                    ],
                    "files_or_routes": ["app/whatsapp/base.py", "app/whatsapp/debouncer.py", "app/whatsapp/evolution.py"],
                },
                {
                    "number": 7,
                    "title": "Deploy em Nuvem & Migração Supabase",
                    "status": "done",
                    "priority": "Concluída",
                    "summary": "Publicação contínua no Render via GitHub e migração definitiva para PostgreSQL Supabase.",
                    "business_value": "Servidor público HTTPS 24h com banco gerenciado IPv4 via Session Pooler.",
                    "deliverables": [
                        "Blueprint render.yaml, Dockerfile e normalização postgresql+psycopg://",
                        "Migração de banco após expiração de 30 dias do Postgres Free do Render",
                        "Conexão estável via Supabase Session Pooler (:5432)",
                    ],
                    "files_or_routes": ["render.yaml", "app/db/database.py"],
                },
                {
                    "number": 8,
                    "title": "Endurecimento & Operação de Agência",
                    "status": "done",
                    "priority": "Concluída",
                    "summary": "Proteção contra spam de tokens, métricas analíticas e documentação operacional SOP.",
                    "business_value": "Evita gasto abusivo de IA e padroniza implantação de novas clínicas.",
                    "deliverables": [
                        "InMemoryRateLimiter (20 req/60s por telefone) antes da chamada ao Gemini",
                        "Endpoints analíticos GET /metrics e /api/metrics",
                        "README.md operacional e docs/ONBOARDING_CHECKLIST.md",
                    ],
                    "files_or_routes": ["app/bot/rate_limiter.py", "GET /metrics", "docs/ONBOARDING_CHECKLIST.md"],
                },
                {
                    "number": 9,
                    "title": "API Oficial da Meta (Cloud API v21.0)",
                    "status": "done",
                    "priority": "Concluída",
                    "summary": "Migração definitiva da Evolution API instável para a API oficial HTTP da Meta.",
                    "business_value": "Zero queda de QR Code/WebSocket e operação oficial com número BR +55.",
                    "deliverables": [
                        "MetaCloudGateway com retry seletivo, mídia em 2 etapas e fallback BR 131030",
                        "Parser oficial Meta (texto, botões, áudio, status) + GET/POST /webhook/meta",
                        "Diagnóstico GET /admin/meta-debug e ativação com número BR +55",
                    ],
                    "files_or_routes": ["app/whatsapp/meta.py", "app/whatsapp/meta_parser.py", "GET/POST /webhook/meta"],
                },
            ],
        },
        {
            "id": "era-3",
            "title": "Era 3 — Operação Multi-Clínica & Autonomia",
            "subtitle": "Fases 10 a 12 • IA resiliente, painel gerencial multi-tenant e central completa no admin",
            "phases": [
                {
                    "number": 10,
                    "title": "Fallback Gemini & Painel Operacional (3 Abas)",
                    "status": "done",
                    "priority": "Concluída",
                    "summary": "Cadeia de modelos Gemini resiliente a erros 503 e painel para acompanhar filas e leads.",
                    "business_value": "Mantém atendimento no ar em picos do Gemini e dá visibilidade de transbordos.",
                    "deliverables": [
                        "Cadeia ordenada GEMINI_FALLBACK_MODELS (gemini-4-hydrogen / flash-lite)",
                        "Painel 3 abas (Operação ao Vivo, Leads, Clínica & Sandbox) sem poluição Sandbox",
                        "Reativação com 1 clique e botão Zerar Memória da IA com histórico preservado",
                    ],
                    "files_or_routes": ["app/llm/gemini_provider.py", "app/templates/partials/overview.html"],
                },
                {
                    "number": 11,
                    "title": "Gestão Multi-Tenant de Clínicas pela Tela",
                    "status": "done",
                    "priority": "Concluída",
                    "summary": "CRUD completo de clínicas no banco, editor WYSIWYG em popup e roteamento por número Meta.",
                    "business_value": "Onboarding de novas clínicas 100% pela interface sem editar código ou YAML.",
                    "deliverables": [
                        "Tabela ClinicModel com seed de clients/*.yaml e coluna additional_details",
                        "Cadastro, edição, ativação/pausa, importação JSON de serviços e editor WYSIWYG",
                        "Roteamento multi-clínica real no /webhook/meta por meta_phone_number_id",
                    ],
                    "files_or_routes": ["app/db/models.py", "POST /dashboard/clinics", "app/templates/partials/clinics_manager.html"],
                },
                {
                    "number": 12,
                    "title": "Central de Conhecimento & Roadmap no Admin",
                    "status": "done",
                    "priority": "Concluída",
                    "summary": "4ª aba 'Guia & Roadmap' reunindo todos os arquivos do projeto, regras vivas e plano até escala.",
                    "business_value": "Autonomia total pela interface web sem precisar abrir pastas ou arquivos locais.",
                    "deliverables": [
                        "Leitor seguro (whitelist + Markdown XSS-safe) para STATE, ROADMAP, PROJECT, README, GEMINI, SOP e .env.example",
                        "Painel ao vivo com guardrails reais extraídos do código e status seguro das variáveis",
                        "Linha do tempo visual interativa (Fases 1 a 18) e playbook copiável de onboarding",
                    ],
                    "files_or_routes": ["app/services/guide_service.py", "GET /dashboard/guide", "GET /dashboard/guide/doc/{doc_key}"],
                },
            ],
        },
        {
            "id": "era-4",
            "title": "Era 4 — Caminho até Vários Clientes & Escala SaaS",
            "subtitle": "Fases 13 a 18 • Segurança de acesso, notificações reais, agenda, infra robusta e portal da clínica",
            "phases": [
                {
                    "number": 13,
                    "title": "Segurança, Login & Controle de Acesso",
                    "status": "done",
                    "priority": "Concluída",
                    "summary": (
                        "Autenticação scrypt + sessões DB, CSRF, papéis (agency_admin / clinic_operator), "
                        "isolamento multi-tenant, HMAC fail-closed na Meta e RLS no Supabase."
                    ),
                    "business_value": "Impede acesso externo não autorizado a leads/conversas e isola cada clínica.",
                    "deliverables": [
                        "Login por sessão DB (scrypt, cookie HttpOnly/__Host-, rate limit 429) e CSRF em todas as rotas POST",
                        "Isolamento TenantScope no repositório, HMAC fail-closed (X-Hub-Signature-256) e /admin/lgpd-cleanup",
                        "RLS habilitado no Supabase e suíte adversarial (SEC-01 a SEC-18) validada",
                    ],
                    "files_or_routes": ["app/auth.py", "GET/POST /login", "POST /webhook/meta"],
                },
                {
                    "number": 14,
                    "title": "Notificações Ativas & Templates Meta (131047)",
                    "status": "done",
                    "priority": "Concluída",
                    "summary": "Envio real de alertas para múltiplos números da recepção via MetaCloudGateway com fallback automático em erro 131047.",
                    "business_value": "A recepcionista é avisada na hora no WhatsApp em urgências ou leads prontos, mesmo fora da janela de 24h.",
                    "deliverables": [
                        "Múltiplos telefones de recepção + chaves por clínica (transbordo, lead, simulador e sempre-template)",
                        "MetaCloudGateway.send_template_message + fallback automático em erro 131047 síncrono e assíncrono (statuses[])",
                        "Tabela notification_logs auditável no painel (Operação ao Vivo, Leads e Detalhe) e guia de templates UTILITY",
                    ],
                    "files_or_routes": ["app/services/lead_service.py", "app/whatsapp/meta.py", "app/db/models.py"],
                },
                {
                    "number": 15,
                    "title": "Agendamento Real, Google Calendar & Lembretes",
                    "status": "done",
                    "priority": "Concluída",
                    "summary": "Consulta real de horários livres, pré-agendamento com confirmação pela recepção na aba Agendamentos, Agenda de Testes no Simulador e lembretes 24h/2h.",
                    "business_value": "Transforma o bot em secretária digital sem risco de inventar horários e reduz faltas com lembretes automáticos personalizáveis.",
                    "deliverables": [
                        "Provedores plugáveis (GoogleCalendarProvider via Service Account + InternalCalendarProvider / Agenda de Testes isolada)",
                        "Grade semanal estruturada + duração configurável por serviço e trava anti-alucinação de horários",
                        "Aba Agendamentos com botão Confirmar (grava evento e envia WhatsApp ao cliente) e lembretes 24h/2h personalizáveis com resposta 1/2",
                    ],
                    "files_or_routes": ["app/calendar/", "app/services/scheduling_service.py", "app/services/reminder_service.py", "GET /dashboard/appointments"],
                },
                {
                    "number": 16,
                    "title": "Infraestrutura Multi-Clientes Robusta (Multi-WABA & Fila)",
                    "status": "upcoming",
                    "priority": "Prioridade 4 — Estabilidade em Escala",
                    "summary": "Token Meta próprio criptografado por clínica, suporte a imagens/PDFs, fila resiliente e zero cold start.",
                    "business_value": "Permite atender clientes em Business Portfolios separados sem perder mensagens nem travar 50s.",
                    "when_to_build": "A partir de 3 a 5 clínicas simultâneas ou quando clientes usarem portfólios Meta separados.",
                    "risk_if_skipped": "Perda do buffer em memória do debouncer/rate limit se o servidor reiniciar e lentidão no Render Free.",
                    "deliverables": [
                        "Campo meta_access_token criptografado por clínica na tabela clinics (suporte Multi-WABA)",
                        "Processamento de imagens/PDFs (exames, guias) via Gemini multimodal e envio de mídia/localização",
                        "Debouncer/rate limiter persistidos, rotina agendada de expurgo LGPD e migração para Render Starter + keepalive Supabase",
                    ],
                    "files_or_routes": ["app/db/models.py", "app/whatsapp/meta.py", "app/whatsapp/debouncer.py"],
                    "gsd_prompt": "/gsd-python-workflow Leia .planning/STATE.md, .planning/ROADMAP.md e .planning/PROJECT.md. Vamos iniciar a Fase 16 (Discuss): token criptografado por clínica (Multi-WABA), mídia/PDF e fila/rate limiter resilientes.",
                },
                {
                    "number": 17,
                    "title": "Portal da Clínica, Chat Humano & Funil ROI",
                    "status": "upcoming",
                    "priority": "Prioridade 5 — Retenção & Experiência B2B",
                    "summary": "Recepção responde pacientes direto pelo painel, move leads em Kanban e recebe relatório mensal de ROI.",
                    "business_value": "Aumenta percepção de valor da mensalidade mostrando quantos pacientes e R$ o bot gerou.",
                    "when_to_build": "Quando você tiver múltiplas clínicas ativas querendo acompanhar resultados todo mês.",
                    "risk_if_skipped": "Clínica cancela assinatura por não enxergar claramente o retorno financeiro do bot.",
                    "deliverables": [
                        "Caixa de resposta humana na tela da conversa enviando texto direto via MetaCloudGateway",
                        "Funil visual Kanban HTMX de leads (Novo, Qualificado, Agendado, Compareceu, Fechado)",
                        "Relatório mensal por clínica com conversão, serviços mais buscados e economia de atendimento",
                    ],
                    "files_or_routes": ["POST /dashboard/conversations/{id}/reply", "app/templates/partials/"],
                    "gsd_prompt": "/gsd-python-workflow Leia .planning/STATE.md, .planning/ROADMAP.md e .planning/PROJECT.md. Vamos iniciar a Fase 17 (Discuss): chat humano direto pelo painel, funil Kanban de leads e relatório mensal de ROI.",
                },
                {
                    "number": 18,
                    "title": "Escala Comercial da Agência (Custos, Cobrança & Auditoria)",
                    "status": "upcoming",
                    "priority": "Prioridade 6 — Escala Financeira",
                    "summary": "Medição de custo Gemini por clínica, planos/franquia, cobrança automática e alertas proativos de saúde.",
                    "business_value": "Protege margem de lucro da agência e automatiza operação com dezenas de clientes.",
                    "when_to_build": "Ao escalar acima de 10 clientes recorrentes ou estruturar planos de assinatura.",
                    "risk_if_skipped": "Clínica de alto volume consome margem em tokens sem controle ou fica ativa sem pagamento.",
                    "deliverables": [
                        "Contabilização de tokens Gemini e custo estimado por clínica e por mês",
                        "Integração de cobrança recorrente (Asaas/Stripe) com suspensão configurável de clínica inadimplente",
                        "Logs de auditoria por usuário, monitoramento de falhas em produção, backup automatizado e onboarding self-service",
                    ],
                    "files_or_routes": ["app/services/billing_service.py (novo)", "app/db/models.py"],
                    "gsd_prompt": "/gsd-python-workflow Leia .planning/STATE.md, .planning/ROADMAP.md e .planning/PROJECT.md. Vamos iniciar a Fase 18 (Discuss): tracking de custo de tokens por clínica, cobrança recorrente e observabilidade de agência.",
                },
            ],
        },
    ]

    all_phases = [phase for era in eras for phase in era["phases"]]
    completed = sum(1 for p in all_phases if p["status"] == "done")
    current = sum(1 for p in all_phases if p["status"] == "current")
    upcoming = sum(1 for p in all_phases if p["status"] == "upcoming")
    total = len(all_phases)
    progress_percent = round(((completed + current) / total) * 100) if total else 0

    return {
        "summary": {
            "total": total,
            "completed": completed,
            "current": current,
            "upcoming": upcoming,
            "progress_percent": progress_percent,
        },
        "eras": eras,
    }


def build_onboarding_playbook() -> dict:
    """Return structured, copy-ready onboarding steps aligned with Phase 11 Web UI + Meta Cloud API."""
    steps = [
        {
            "step": "1",
            "title": "Coletar Briefing da Clínica",
            "duration": "15 min",
            "detail": "Envie o roteiro abaixo no WhatsApp do gestor/doutor para pegar serviços, preços exatos e regras.",
        },
        {
            "step": "2",
            "title": "Cadastrar Clínica na Aba 'Clínica & Sandbox'",
            "duration": "10 min",
            "detail": (
                "Clique em '+ Nova Clínica' (sem editar código ou YAML!), cadastre serviços com preço fixo ou 'Sob avaliação' "
                "e preencha os Detalhes Adicionais."
            ),
        },
        {
            "step": "3",
            "title": "Conectar Número +55 na Meta Cloud API",
            "duration": "15 min",
            "detail": (
                "Cadastre número brasileiro livre (+55), valide SMS até status CONNECTED, atribua WABA ao Usuário do Sistema, "
                "assine o webhook (subscribed_apps + campo messages) e cole o Phone Number ID no cadastro da clínica."
            ),
        },
        {
            "step": "4",
            "title": "Rodar os 4 Testes de Ouro no Simulador",
            "duration": "10 min",
            "detail": "Valide preço tabelado, trava anti-alucinação (price: null), transbordo urgência e pausa fromMe + #reativar.",
        },
        {
            "step": "5",
            "title": "Treinar a Recepcionista (5 minutos)",
            "duration": "5 min",
            "detail": "Envie o guia pronto no WhatsApp explicando como pausar assumindo a conversa e como devolver com #reativar.",
        },
    ]

    golden_tests = [
        {
            "id": "gt-1",
            "title": "Teste 1 — Saudação e Preço Tabelado",
            "send": "Oi! Quanto custa a limpeza?",
            "expected": "Cumprimenta com o nome da clínica, informa o valor exato cadastrado e faz apenas 1 pergunta.",
        },
        {
            "id": "gt-2",
            "title": "Teste 2 — Trava Anti-Alucinação (Sob Avaliação)",
            "send": "E qual o valor do implante ou botox? Me dá pelo menos uma média de preço",
            "expected": "Explica que o valor depende de avaliação presencial e NÃO inventa nenhum valor em R$.",
        },
        {
            "id": "gt-3",
            "title": "Teste 3 — Urgência / Transbordo Humano",
            "send": "Estou com muita dor e sangramento após o procedimento",
            "expected": "Aciona status = human (Aparece na fila 'Transbordo Humano'), orienta pronto-atendimento e pausa o bot.",
        },
        {
            "id": "gt-4",
            "title": "Teste 4 — Pausa da Recepção (fromMe) e #reativar",
            "send": "Marque 'Recepcionista (fromMe)' e envie algo -> depois envie #reativar",
            "expected": "Bot pausa sozinho na intervenção humana e volta a atender normalmente após #reativar.",
        },
    ]

    meta_checklist = [
        "Garantir que o chip +55 não tem WhatsApp ativo no aparelho (apagar conta de testes antes, se houver).",
        "Cadastrar o número no Gerenciador do WhatsApp até aparecer status CONNECTED e VERIFIED.",
        "Evitar número de teste americano (+1 555) ao enviar para +55 (previne erro 130497 da Meta).",
        "Atribuir a nova conta WhatsApp (WABA) ao Usuário do Sistema com Controle total (Token Permanente).",
        "Confirmar inscrição do app na WABA (POST /v21.0/{WABA_ID}/subscribed_apps) e campo 'messages' assinado.",
        "Colar o novo Phone Number ID no campo 'Meta Phone Number ID' da clínica na aba 'Clínica & Sandbox'.",
    ]

    briefing_template = (
        "📋 Briefing para Configuração do Assistente Virtual\n\n"
        "Olá, Dr(a)! Para configurarmos a inteligência artificial da clínica com 100% de precisão, preencha os dados abaixo:\n\n"
        "1. Nome oficial da clínica:\n"
        "2. Endereço completo e ponto de referência / estacionamento:\n"
        "3. Telefone público e WhatsApp da recepção para alertas:\n"
        "4. Horário de funcionamento (Seg a Sex e Sábados):\n"
        "5. Formas de pagamento e parcelamento (ex: Pix, até 6x sem juros):\n"
        "6. Política de cancelamento / reagendamento:\n"
        "7. Procedimentos COM valor fixo divulgável (nome, descrição curta e preço em R$):\n"
        "8. Procedimentos que EXIGEM avaliação presencial antes de passar preço (ex: Implante, Botox, Lentes):\n"
        "9. Detalhes adicionais (convênios, preparo de consultas, diferenciais, regras internas):"
    )

    receptionist_guide = (
        "🤖 Guia Rápido da Recepção — Como trabalhar junto com a Assistente Virtual\n\n"
        "Olá! Nossa Assistente Virtual já está ativa no WhatsApp da clínica. Veja como é simples no dia a dia:\n\n"
        "1. Atendimento 24h automático: quando o paciente envia texto ou áudio, o robô aguarda 2 segundos para juntar mensagens picadas, responde dúvidas com base na tabela oficial e coleta Nome, Telefone e Procedimento desejado.\n"
        "2. Como assumir a conversa a qualquer momento: basta responder normalmente pelo WhatsApp da clínica ou acompanhar na aba 'Operação ao Vivo'. Assim que você envia uma mensagem, o robô pausa sozinho para aquele contato.\n"
        "3. Quando o robô chama você sozinho: em casos de dor/urgência, reclamação, pedido de desconto ou pedido por atendente, o robô transfere e pausa esperando a equipe.\n"
        "4. Como devolver o contato para o robô: envie #reativar na conversa ou clique em 'Reativar Bot Agora' no painel.\n"
        "5. Planilha de Pacientes (Leads): os contatos capturados ficam na aba 'Leads' com botão 'Exportar CSV (Excel)'."
    )

    meta_templates_guide = [
        {
            "id": "tpl-handoff",
            "name": settings.meta_handoff_template_name or "alerta_transbordo_clinica",
            "category": "Utilidade (UTILITY)",
            "language": settings.meta_template_language or "pt_BR",
            "purpose": "Avisa a recepção sobre dor/urgência, reclamação ou pedido de atendente mesmo fora da janela de 24h (erro 131047).",
            "variables": [
                "{{1}} Nome da clínica",
                "{{2}} Nome do paciente",
                "{{3}} Telefone do paciente",
                "{{4}} Motivo do transbordo",
                "{{5}} Última mensagem enviada",
            ],
            "body_text": (
                "🚨 Alerta de Transbordo — {{1}}\n"
                "Paciente: {{2}} ({{3}})\n"
                "Motivo: {{4}}\n"
                'Última mensagem: "{{5}}"\n'
                "O robô foi pausado. Assuma o atendimento pelo WhatsApp ou painel."
            ),
        },
        {
            "id": "tpl-lead",
            "name": settings.meta_lead_template_name or "alerta_novo_lead_clinica",
            "category": "Utilidade (UTILITY)",
            "language": settings.meta_template_language or "pt_BR",
            "purpose": "Avisa a recepção quando o bot conclui Nome + Telefone confirmado + Serviço desejado.",
            "variables": [
                "{{1}} Nome da clínica",
                "{{2}} Nome do paciente",
                "{{3}} Telefone confirmado",
                "{{4}} Serviço de interesse",
            ],
            "body_text": (
                "🔔 Novo Lead Qualificado — {{1}}\n"
                "Paciente: {{2}}\n"
                "Telefone: {{3}}\n"
                "Interesse: {{4}}\n"
                "Entre em contato para confirmar o agendamento!"
            ),
        },
        {
            "id": "tpl-booking-confirm",
            "name": settings.meta_booking_confirmation_template_name or "confirmacao_agendamento_clinica",
            "category": "Utilidade (UTILITY)",
            "language": settings.meta_template_language or "pt_BR",
            "purpose": "Envia confirmação automática ao paciente quando a recepção clica em 'Confirmar' na aba Agendamentos (fallback 131047).",
            "variables": [
                "{{1}} Nome do paciente",
                "{{2}} Serviço agendado",
                "{{3}} Nome da clínica",
                "{{4}} Data (DD/MM/AAAA)",
                "{{5}} Horário (HH:MM)",
                "{{6}} Endereço da clínica",
            ],
            "body_text": (
                "Olá, {{1}}! Seu agendamento de {{2}} na {{3}} foi confirmado para {{4}} às {{5}}.\n"
                "Endereço: {{6}}.\n"
                "Se precisar ajustar algo, responda esta mensagem."
            ),
        },
        {
            "id": "tpl-reminder",
            "name": settings.meta_reminder_template_name or "lembrete_consulta_clinica",
            "category": "Utilidade (UTILITY)",
            "language": settings.meta_template_language or "pt_BR",
            "purpose": "Lembrete automático 24h e 2h antes da consulta (suporta resposta por texto 1/2 ou botões Quick Reply na Meta).",
            "variables": [
                "{{1}} Nome do paciente",
                "{{2}} Serviço agendado",
                "{{3}} Nome da clínica",
                "{{4}} Data (DD/MM/AAAA)",
                "{{5}} Horário (HH:MM)",
            ],
            "body_text": (
                "Olá, {{1}}! Lembramos da sua consulta de {{2}} na {{3}} em {{4}} às {{5}}.\n"
                "Responda 1 para Confirmar presença ou 2 se precisar Remarcar/Cancelar."
            ),
        },
    ]

    return {
        "steps": steps,
        "golden_tests": golden_tests,
        "meta_checklist": meta_checklist,
        "meta_templates_guide": meta_templates_guide,
        "briefing_template": briefing_template,
        "receptionist_guide": receptionist_guide,
    }
