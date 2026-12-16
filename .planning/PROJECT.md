# PROJECT.md — Bot de Atendimento Clínico via WhatsApp (Agência / SaaS B2B)

> Documento mestre de contexto arquitetural e operacional do projeto. Qualquer nova conversa deve ler este arquivo junto com `.planning/STATE.md` [[STATE]]  e `.planning/ROADMAP.md` [[ROADMAP]] antes de propor mudanças.

---

## 1. Visão e Regras Inegociáveis

* **Objetivo do Produto:** Assistente virtual de atendimento, triagem e qualificação de leads via WhatsApp para clínicas odontológicas, médicas e estéticas no Brasil, operando em modelo multi-clínica com persistência no banco (`ClinicModel`), seed inicial via `clients/<clinica>.yaml` e roteamento por `meta_phone_number_id`.
* **Pilha Tecnológica Estrita (100% Python — Zero Node.js):**
  * **Proibido:** Node.js, `npm`, `npx`, `yarn`, `bun`, React, Next.js, Vue, Svelte, Angular ou qualquer etapa de build JS.
  * **Backend:** Python 3.11+, FastAPI, Uvicorn, Pydantic v2 (`pydantic-settings`), `httpx`, PyYAML.
  * **Banco de Dados:** SQLAlchemy 2.0+ (`SQLite` local `clinic_bot.db`; PostgreSQL em produção no **Supabase** com RLS habilitado e `?sslmode=require` automático em produção via `DATABASE_URL` no Render, usando `psycopg[binary]`).
  * **IA:** SDK oficial `google-genai` (`GeminiProvider` com modelo padrão `gemini-4-hydrogen`, cadeia ordenada de fallback em `GEMINI_FALLBACK_MODELS`, saída JSON `BotResponse` e transcrição multimodal de áudio).
  * **Frontend / UI:** Templates Jinja2 (`app/templates/index.html` e `app/templates/partials/*`) + **HTMX** + **Tailwind CSS** (CDN) + JavaScript vanilla.
  * **Qualidade:** `pytest` e `ruff`.
* **Workflow:** `/gsd-python-workflow` — sempre seguir **Discuss ➔ Plan (`implementation_plan.md`) ➔ Execute (`task.md`) ➔ Verify (`pytest` + `ruff` + servidor local clicável)**.
* **Regra de Transparência:** Sempre explicar em português natural o que pretende fazer e pedir autorização antes de editar arquivos, rodar comandos ou criar planos.

---

## 2. Regras de Negócio & Guardrails de Segurança

1. **Anti-Alucinação de Preços (`enforce_price_guardrail` em `app/bot/guardrails.py`):**
   * Somente preços numéricos explícitos cadastrados na clínica podem ser informados (`price: float`).
   * Procedimentos com `price: null` exigem avaliação presencial; qualquer valor inventado em `R$` na saída do LLM é interceptado deterministicamente.
2. **Bloqueio Médico & Anti-Jailbreak (`check_input_guardrails`):**
   * Bloqueia prescrição de medicamentos, diagnósticos, garantias de resultado e ataques de prompt injection.
3. **Transbordo Humano & Intervenção (`app/bot/handoff.py` e `app/bot/orchestrator.py`):**
   * Aciona `status = "human"` em dor/urgência, reclamação, pedido explícito de atendente, negociação de desconto ou 2 turnos consecutivos não compreendidos.
   * Intervenção da equipe (`from_me=True`) pausa o bot automaticamente; comando `#reativar` (restrito a `from_me=True` e bloqueado em áudio) ou o botão **Reativar Bot Agora** no painel devolvem o chat para `status = "bot"`.
   * Opt-out explícito (`parar`, `sair`, `cancelar atendimento`, `não quero mais`) avaliado após gatilhos de urgência clínica.
4. **Qualificação Progressiva de Leads, Multi-Tenancy & LGPD:**
   * Coleta `name`, `phone` (`phone_confirmed`) e `desired_service` sem expor o telefone bruto do paciente no `system_prompt` enviado ao LLM.
   * Idempotência via `external_message_id` (inclusive pré-transcrição de áudio), rate limit *thread-safe* (`InMemoryRateLimiter` 20 req/60s), mascaramento em logs e purge LGPD em `POST /admin/lgpd-cleanup`.
   * Autenticação por sessão DB (`hashlib.scrypt`), CSRF (`X-CSRF-Token`), RBAC (`agency_admin` vs `clinic_operator`) e isolamento `TenantScope` no repositório.

---

## 3. Mapa de Arquitetura e Módulos

```text
Chatbots/
│   ├── .planning/
│   │   ├── PROJECT.md                        # Este guia mestre de contexto
│   │   ├── ROADMAP.md                        # Histórico (Fases 1–15 concluídas, 16–18 futuras)
│   │   └── STATE.md                          # Estado vivo atual e backlog priorizado
│   ├── GEMINI.md                             # Auto-orientação para novas conversas no workspace
├── app/
│   ├── auth.py                           # Autenticação scrypt, sessões DB, cookies HttpOnly, CSRF e RBAC
│   ├── main.py                           # Servidor FastAPI, rotas HTMX protegidas, CRUD clínicas, agendamentos, webhooks e guia
│   ├── config.py                         # Settings (pydantic-settings) lendo .env e env vars
│   ├── bot/
│   │   ├── clinic_config.py              # Validador Pydantic de clínicas, grade semanal e loader YAML/DB
│   │   ├── guardrails.py                 # Travas determinísticas (NFKC/zero-width, preços, bloqueio médico)
│   │   ├── handoff.py                    # Gatilhos de transbordo e comando #reativar
│   │   ├── orchestrator.py               # Pipeline principal (idempotência, lembretes, agenda real, LLM, áudio, leads)
│   │   ├── parser.py                     # Parse JSON e SAFE_FALLBACK_REPLY
│   │   ├── prompt_builder.py             # Prompt dinâmico com catálogo, horários livres reais, additional_details e LGPD
│   │   ├── rate_limiter.py               # Janela deslizante em memória (thread-safe e com eviction)
│   │   └── schemas.py                    # Contratos Pydantic (BotResponse, BookingRequest, LeadFields)
│   ├── calendar/
│   │   ├── base.py                       # Interface CalendarProvider, BusyInterval, CalendarEvent e SlotOption
│   │   ├── factory.py                    # Seleção Google Calendar vs Interna vs Agenda de Testes (/chat)
│   │   ├── google_provider.py            # GoogleCalendarProvider (REST v3 + Service Account via google-auth/httpx)
│   │   ├── internal_provider.py          # InternalCalendarProvider (banco + Agenda de Testes isolada)
│   │   └── slot_engine.py                # Motor de slots livres, duração por serviço e parser de eventos manuais
│   ├── db/
│   │   ├── database.py                   # Engine SQLite/PostgreSQL com SSL prod e migrações aditivas
│   │   ├── models.py                     # Conversation, Message, Lead, Clinic, User, UserSession, NotificationLog, Appointment, AppointmentReminder
│   │   └── repository.py                 # Persistência com TenantScope, agendamentos, lembretes, idempotência e LGPD
│   ├── llm/
│   │   ├── base.py                       # LLMProvider, MockLLMProvider e LLMProviderError
│   │   ├── factory.py                    # Seleção gemini / mock
│   │   └── gemini_provider.py            # Cliente google-genai (turnos estruturados, fallback e allowlist de áudio)
│   ├── services/
│   │   ├── export_service.py             # Exportação CSV (UTF-8 BOM + anti-formula injection)
│   │   ├── guide_service.py              # Central de Conhecimento: whitelist docs, Markdown XSS-safe, regras e timeline 1–18
│   │   ├── lead_service.py               # Qualificação de leads, mascaramento LGPD, alertas ativos Meta e fallback 131047
│   │   ├── reminder_service.py           # Sincronização de eventos manuais Google e disparo idempotente 24h/2h
│   │   └── scheduling_service.py         # Pré-agendamentos, botão Confirmar, remarcação e confirmação WhatsApp
│   ├── whatsapp/
│   │   ├── base.py                       # WhatsAppGateway (texto/template), sanitize_template_parameter e SendMessageResult
│   │   ├── debouncer.py                  # MessageDebouncer assíncrono não-bloqueante por clínica + telefone
│   │   ├── evolution.py                  # EvolutionGateway + MockWhatsAppGateway (texto/template/131047) + clean_phone_number
│   │   ├── factory.py                    # get_whatsapp_gateway() ("auto", "meta", "evolution", "mock")
│   │   ├── meta.py                       # MetaCloudGateway (Graph API v21.0, template, mídia validada e fallback 131030)
│   │   ├── meta_parser.py                # parse_meta_webhook, extract_meta_statuses, verify_meta_signature (fail-closed)
│   │   └── parser.py                     # ParsedWebhookMessage e parse_evolution_webhook
│   └── templates/
│       ├── index.html                    # Painel 5 Abas com role-aware UI, CSRF HTMX e SRI
│       ├── login.html                    # Tela de autenticação com CSRF pré-login
│       └── partials/                     # overview, appointments_panel, conversations_list, conversation_detail, leads_table, clinics_manager, users_manager, clinic_form, guide_hub...
├── clients/
│   └── clinica_exemplo.yaml              # Seed inicial da Clínica Sorriso & Estética
├── docs/
│   └── ONBOARDING_CHECKLIST.md           # Manual SOP de implantação para novas clínicas
├── scripts/
│   ├── backfill_clinic_ids.py            # Backfill seguro (--dry-run / --apply) de clinic_id em registros legados
│   ├── create_user.py                    # CLI para criar usuários ou gerar hash scrypt (ADMIN_PASSWORD_HASH)
│   └── export_leads.py                   # Exportação CLI de leads para exports/
├── tests/                                # Suíte pytest completa (unitários, integração, segurança adversarial, auth/tenancy e eval)
├── .env.example                          # Modelo de variáveis (sem segredos)
├── render.yaml                           # Blueprint Render (em produção, DATABASE_URL sobrescrito para Supabase)
├── requirements.txt                      # Dependências Python de produção pinadas
└── requirements-dev.txt                  # Dependências de desenvolvimento (pytest, ruff)
```

---

## 4. Rotas HTTP Principais (`app/main.py`)

| Método | Rota | Finalidade |
| :--- | :--- | :--- |
| `GET / POST` | `/login`, `/logout` | Autenticação em cookie `HttpOnly` (`scrypt` + sessões DB + CSRF pré-login e logout) |
| `GET` | `/` | Dashboard operacional HTMX/Tailwind autenticado (5 abas p/ admin; 4 abas escopadas p/ operador) |
| `GET` | `/health` | Healthcheck (`{"status": "ok"}` mínimo em produção; metadados em desenvolvimento) |
| `GET` | `/dashboard/overview` | Parcial HTMX com infraestrutura ao vivo e KPIs filtráveis por `TenantScope` |
| `GET / POST` | `/dashboard/appointments*` | Fila de pré-agendamentos, confirmação com envio WhatsApp, Agenda de Testes e sync Google |
| `GET / POST` | `/dashboard/conversations*` | Fila, detalhes, reativação e Zerar Memória da IA (com `TenantScope` e CSRF) |
| `GET / POST` | `/dashboard/clinics*` | CRUD completo de clínicas no banco (`agency_admin` + CSRF) |
| `GET / POST` | `/admin/users*` | Criação e ativação/bloqueio de operadores de clínica e administradores (`agency_admin` + CSRF) |
| `GET` | `/dashboard/guide` | Central de Conhecimento, regras vivas, linha do tempo 1–18 e playbook (`agency_admin`) |
| `GET` | `/dashboard/guide/doc/{doc_key}` | Leitor Markdown seguro restrito aos documentos permitidos (`agency_admin`) |
| `POST` | `/chat`, `/chat/reset` | Simulador Sandbox isolado (`web_<slug>:u<id>:<suffix>`, autenticado + CSRF) |
| `GET` | `/leads`, `/leads/export.csv` | Tabela HTMX de leads e CSV (`utf-8-sig` anti-formula injection) escopados por clínica |
| `GET` | `/metrics`, `/api/metrics` | Métricas consolidadas escopadas por papel em JSON |
| `GET / POST` | `/webhook/meta` | Verificação `hub.challenge` e recebimento oficial da Meta (`X-Hub-Signature-256` obrigatório) |
| `GET` | `/admin/meta-debug` | Diagnóstico mascarado em memória dos últimos 25 eventos Meta (`X-Admin-Token` ou `agency_admin`) |
| `POST` | `/admin/reminders/run` | Sincronização de agenda e disparo de lembretes 24h/2h (`X-Admin-Token` ou `agency_admin` + CSRF) |
| `POST` | `/admin/lgpd-cleanup` | Purge LGPD de conversas/leads/agendamentos antigos (`X-Admin-Token` ou `agency_admin` + CSRF) |
| `POST` | `/webhook/evolution` | Webhook alternativo da Evolution API v2 (`X-Webhook-Secret`, desabilitado em modo Meta) |
| `POST` | `/admin/init-evolution-schema` | Criação auxiliar de schema `evolution` no PostgreSQL (`agency_admin` + CSRF) |

---

## 5. Lições Operacionais (Meta Cloud API & Supabase + Render)

* **Tokens:** Tokens temporários da tela inicial expiram rápido (`code=190`); usar sempre **Token Permanente de Usuário do Sistema** (`Administrador` com `whatsapp_business_management` e `whatsapp_business_messaging`).
* **Assinatura do App na WABA:** Sempre garantir que o app esteja inscrito na WABA (`POST /v21.0/{WABA_ID}/subscribed_apps`), caso contrário eventos podem aparecer no painel da Meta sem disparar POST ao servidor.
* **Restrição Brasil (`130497`):** Portfólios novos usando o número de teste americano `+1 (555)` sofrem bloqueio `130497` ao responder para `+55`. O uso de um número brasileiro real (`+55 11`) resolveu completamente o bloqueio.
* **Janela de 24h (`131047`):** Mensagens de texto livre só podem ser enviadas dentro de 24h da última mensagem do cliente para **aquele mesmo número**.
* **Expiração do Render Free Postgres (30 dias):** O banco gratuito do Render expira após 30 dias, causando loop de crash `Exited with status 3` no `init_db()`. Por isso a produção foi migrada para o **Supabase** (`us-east-1`).
* **Supabase Session Pooler no Render Free (IPv4 vs IPv6):** A conexão direta do Supabase (`db.<ref>.supabase.co`) usa apenas IPv6 (inacessível no Render Free); usar sempre o **Session Pooler** (`*.pooler.supabase.com:5432`) mantendo o usuário completo com prefixo do projeto (`postgres.<project_ref>`). Evitar Transaction Pooler (`:6543`) com `psycopg` v3 para não conflitar com *prepared statements*.
* **Senha na `DATABASE_URL`:** Usar senha alfanumérica (sem `@`, `#`, `/`, `%`, `:`) e remover os colchetes `[YOUR-DATABASE-PASSWORD]` ao colar a URI no Render.

---

## 6. Comandos Locais Essenciais (Windows PowerShell)

```powershell
# Rodar todos os testes
.\venv\Scripts\python -m pytest -v

# Verificar qualidade/lint
.\venv\Scripts\python -m ruff check .

# Subir servidor local de desenvolvimento
.\venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```
