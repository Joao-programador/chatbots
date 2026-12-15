# PROJECT.md — Bot de Atendimento Clínico via WhatsApp (Agência / SaaS B2B)

> Documento mestre de contexto arquitetural e operacional do projeto. Qualquer nova conversa deve ler este arquivo junto com `.planning/STATE.md` [[STATE]]  e `.planning/ROADMAP.md` [[ROADMAP]] antes de propor mudanças.

---

## 1. Visão e Regras Inegociáveis

* **Objetivo do Produto:** Assistente virtual de atendimento, triagem e qualificação de leads via WhatsApp para clínicas odontológicas, médicas e estéticas no Brasil, operando em modelo multi-clínica com persistência no banco (`ClinicModel`), seed inicial via `clients/<clinica>.yaml` e roteamento por `meta_phone_number_id`.
* **Pilha Tecnológica Estrita (100% Python — Zero Node.js):**
  * **Proibido:** Node.js, `npm`, `npx`, `yarn`, `bun`, React, Next.js, Vue, Svelte, Angular ou qualquer etapa de build JS.
  * **Backend:** Python 3.11+, FastAPI, Uvicorn, Pydantic v2 (`pydantic-settings`), `httpx`, PyYAML.
  * **Banco de Dados:** SQLAlchemy 2.0+ (`SQLite` local `clinic_bot.db`; PostgreSQL em produção no **Supabase** configurado via `DATABASE_URL` no Render, com `psycopg[binary]` / `psycopg2-binary`).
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
   * Intervenção da equipe (`from_me=True`) pausa o bot automaticamente; comando `#reativar` (e variações) ou o botão **Reativar Bot Agora** no painel devolvem o chat para `status = "bot"`.
   * Opt-out imediato em palavras como `parar`, `sair`, `cancelar`, `não quero mais`.
4. **Qualificação Progressiva de Leads & LGPD:**
   * Coleta `name`, `phone` (`phone_confirmed`) e `desired_service` sem interrogar o paciente.
   * Idempotência via `external_message_id`, rate limit por telefone (`InMemoryRateLimiter` 20 req/60s), mascaramento e purge LGPD em `app/db/repository.py`.

---

## 3. Mapa de Arquitetura e Módulos

```text
Chatbots/
├── .planning/
│   ├── PROJECT.md                        # Este guia mestre de contexto
│   ├── ROADMAP.md                        # Histórico (Fases 1–12 concluídas, 13–18 futuras)
│   └── STATE.md                          # Estado vivo atual e backlog priorizado
├── GEMINI.md                             # Auto-orientação para novas conversas no workspace
├── app/
│   ├── main.py                           # Servidor FastAPI, rotas HTMX (4 abas), CRUD clínicas, webhooks e guia
│   ├── config.py                         # Settings (pydantic-settings) lendo .env e env vars
│   ├── bot/
│   │   ├── clinic_config.py              # Validador Pydantic de clínicas e loader YAML/DB
│   │   ├── guardrails.py                 # Travas determinísticas de entrada e preço
│   │   ├── handoff.py                    # Gatilhos de transbordo e comando #reativar
│   │   ├── orchestrator.py               # Pipeline principal (idempotência, rate limit, DB, LLM, leads)
│   │   ├── parser.py                     # Parse JSON e SAFE_FALLBACK_REPLY
│   │   ├── prompt_builder.py             # Prompt dinâmico com catálogo em tempo real e additional_details
│   │   ├── rate_limiter.py               # Janela deslizante em memória
│   │   └── schemas.py                    # Contratos Pydantic (BotResponse, LeadFields)
│   ├── db/
│   │   ├── database.py                   # Engine SQLite/PostgreSQL com normalização e migração leve
│   │   ├── models.py                     # ConversationModel, MessageModel, LeadModel, ClinicModel
│   │   └── repository.py                 # Persistência, multi-clínica, idempotência, LGPD e métricas
│   ├── llm/
│   │   ├── base.py                       # LLMProvider, MockLLMProvider e LLMProviderError
│   │   ├── factory.py                    # Seleção gemini / mock
│   │   └── gemini_provider.py            # Cliente google-genai (cadeia de fallback + áudio)
│   ├── services/
│   │   ├── export_service.py             # Exportação CSV (UTF-8 BOM)
│   │   ├── guide_service.py              # Central de Conhecimento: whitelist docs, Markdown XSS-safe, regras e timeline 1–18
│   │   └── lead_service.py               # Qualificação de leads, mascaramento LGPD e formatação de alertas
│   ├── whatsapp/
│   │   ├── base.py                       # WhatsAppGateway e SendMessageResult
│   │   ├── debouncer.py                  # MessageDebouncer assíncrono (2s padrão, isolado por clínica + telefone)
│   │   ├── evolution.py                  # EvolutionGateway + MockWhatsAppGateway + clean_phone_number
│   │   ├── factory.py                    # get_whatsapp_gateway() ("auto", "meta", "evolution", "mock")
│   │   ├── meta.py                       # MetaCloudGateway (Graph API v21.0 + mídia + fallback 131030)
│   │   ├── meta_parser.py                # parse_meta_webhook, extract_meta_statuses, verify_meta_signature
│   │   └── parser.py                     # ParsedWebhookMessage e parse_evolution_webhook
│   └── templates/
│       ├── index.html                    # Painel 4 Abas (Operação ao Vivo, Leads, Clínica & Sandbox, Guia & Roadmap)
│       └── partials/                     # overview, conversations_list, conversation_detail, leads_table, clinics_manager, clinic_form, guide_hub, guide_doc_viewer...
├── clients/
│   └── clinica_exemplo.yaml              # Seed inicial da Clínica Sorriso & Estética
├── docs/
│   └── ONBOARDING_CHECKLIST.md           # Manual SOP de implantação para novas clínicas
├── tests/                                # Suíte pytest completa (unitários, integração, eval, dashboard e guia)
├── .env.example                          # Modelo de variáveis (sem segredos)
├── render.yaml                           # Blueprint Render (em produção, DATABASE_URL sobrescrito para Supabase)
└── requirements.txt                      # Dependências Python
```

---

## 4. Rotas HTTP Principais (`app/main.py`)

| Método | Rota | Finalidade |
| :--- | :--- | :--- |
| `GET` | `/` | Dashboard admin HTMX/Tailwind (4 abas: Operação ao Vivo, Leads, Clínica & Sandbox, Guia & Roadmap) |
| `GET` | `/health` | Status da aplicação, modelo Gemini, cadeia de fallback e `whatsapp_provider` ativo |
| `GET` | `/dashboard/overview` | Parcial HTMX com infraestrutura ao vivo e KPIs filtráveis |
| `GET` | `/dashboard/conversations*` | Fila de atendimentos, detalhes, reativação com 1 clique e Zerar Memória da IA |
| `GET / POST` | `/dashboard/clinics*` | CRUD completo de clínicas no banco, ativação/pausa e definição de padrão |
| `GET` | `/dashboard/guide` | Central de Conhecimento, regras vivas, linha do tempo 1–18 e playbook |
| `GET` | `/dashboard/guide/doc/{doc_key}` | Leitor Markdown seguro restrito aos documentos permitidos |
| `POST` | `/chat`, `/chat/reset` | Simulador Sandbox isolado (suporta `from_me=true` e seletor de clínica) |
| `GET` | `/leads`, `/leads/export.csv` | Tabela HTMX de leads e download em CSV (`utf-8-sig`) para Excel |
| `GET` | `/metrics`, `/api/metrics` | Métricas consolidadas da agência em JSON |
| `GET / POST` | `/webhook/meta` | Verificação `hub.challenge` e recebimento oficial de mensagens, áudios e status da Meta |
| `GET` | `/admin/meta-debug` | Diagnóstico em memória dos últimos 25 eventos Meta (protegido por `secret`) |
| `POST` | `/webhook/evolution` | Webhook legado/alternativo da Evolution API v2 |
| `GET` | `/admin/init-evolution-schema` | Criação auxiliar de schema `evolution` no PostgreSQL |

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
