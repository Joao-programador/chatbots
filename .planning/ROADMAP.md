# ROADMAP — Chatbot de Atendimento via WhatsApp com IA

## Visão Geral
Plataforma modular (modelo Agência / SaaS B2B) para automação de atendimento, triagem inteligente e qualificação de leads de clínicas estéticas e odontológicas via WhatsApp, construída **100% em Python** (FastAPI + SQLAlchemy + Google Gemini + Jinja2 + HTMX + Tailwind CSS).

---

## Fases Concluídas

- [x] **Fase 1: Esqueleto do Projeto**
  - [x] Ambiente virtual (`venv`), segurança (`.env`, `.gitignore`) e dependências
  - [x] Estrutura modular e `app/config.py` (`pydantic-settings`)
  - [x] FastAPI, rota `/health` e dashboard visual HTMX + Tailwind

- [x] **Fase 2: Cérebro no Terminal**
  - [x] Interface abstrata `LLMProvider`, `MockLLMProvider` e `GeminiProvider` resiliente
  - [x] Carregamento e validação YAML de clínicas (`app/bot/clinic_config.py`, `clients/*.yaml`)
  - [x] Prompt builder blindado (`app/bot/prompt_builder.py`) e orquestrador de conversa (`app/bot/orchestrator.py`)
  - [x] Simulador web interativo via HTMX (`POST /chat`, `POST /chat/reset`)

- [x] **Fase 3: Banco de Dados e Gestão de Leads**
  - [x] SQLAlchemy (`SQLite` local / `PostgreSQL` em produção) e modelos (`Conversation`, `Message`, `Lead`)
  - [x] Repositório com idempotência (`external_message_id`), mascaramento e retenção LGPD
  - [x] Exportação de leads em CSV Excel UTF-8 BOM (`GET /leads/export.csv`) e tabela ao vivo (`GET /leads`)

- [x] **Fase 4: Transbordo Humano (Handoff) e Pausa**
  - [x] Detector determinístico de gatilhos (`app/bot/handoff.py`: dor/urgência, reclamação, atendente, desconto)
  - [x] Pausa automática na intervenção humana (`fromMe=True`) e comando de reativação (`#reativar`)

- [x] **Fase 5: Suíte de Avaliação Automatizada**
  - [x] Guardrails determinísticos de entrada (`check_input_guardrails`) e saída (`enforce_price_guardrail`)
  - [x] Transcrição multimodal de áudio (`process_audio_message`) e idempotência
  - [x] 22 cenários de avaliação em `tests/test_evaluation_suite.py`

- [x] **Fase 6: Integração WhatsApp (Evolution API v2)**
  - [x] Interface `WhatsAppGateway` (`app/whatsapp/base.py`) e `EvolutionGateway` (`app/whatsapp/evolution.py`)
  - [x] Webhook `POST /webhook/evolution` e `MessageDebouncer` de 2s (`app/whatsapp/debouncer.py`)

- [x] **Fase 7: Deploy em Produção na Nuvem**
  - [x] Blueprints e configs (`render.yaml`, `Procfile`, `railway.json`, `Dockerfile`)
  - [x] Normalização `postgresql+psycopg://` e driver `psycopg` v3 para Render
  - [x] Migração do banco de produção para **Supabase** (Session Pooler IPv4 `aws-2-us-east-1.pooler.supabase.com:5432`)

- [x] **Fase 8: Endurecimento e Operação de Agência**
  - [x] Rate limiting em memória (`app/bot/rate_limiter.py`) contra spam/abuso de tokens
  - [x] Endpoints analíticos de métricas (`GET /metrics`, `GET /api/metrics`)
  - [x] Documentação operacional (`README.md`) e checklist (`docs/ONBOARDING_CHECKLIST.md`)

- [x] **Fase 9: API Oficial da Meta (WhatsApp Business Cloud API)**
  - [x] `MetaCloudGateway` (`app/whatsapp/meta.py`) com envio Graph API v21.0, mídia em 2 etapas e fallback BR (`131030`)
  - [x] `parse_meta_webhook`, `extract_meta_statuses` e `verify_meta_signature` (`app/whatsapp/meta_parser.py`)
  - [x] Rotas `GET/POST /webhook/meta` e `GET /admin/meta-debug` em `app/main.py`
  - [x] Produção ativa no Render com número brasileiro `+55 11` e token permanente de System User

- [x] **Fase 10: Fallback Resiliente do Gemini & Painel Operacional**
  - [x] Cadeia configurável de fallback Gemini (`GEMINI_FALLBACK_MODELS`), áudio resiliente e classificação estruturada
  - [x] Painel HTMX/Tailwind (3 abas iniciais), fila de transbordo, histórico completo, reativação com 1 clique e Zerar Memória da IA

- [x] **Fase 11: Gestão Completa de Clínicas pela Tela & Multi-Tenant**
  - [x] Persistência de clínicas (`ClinicModel`) no banco com seed idempotente de `clients/*.yaml` e `additional_details`
  - [x] Cadastro, edição, ativação/pausa, importação JSON e editor popup WYSIWYG 100% pela interface HTMX
  - [x] Roteamento multi-clínica real no `/webhook/meta` por `meta_phone_number_id` com sessões isoladas

- [x] **Fase 12: Central de Conhecimento, Leitor de Documentos & Linha do Tempo Visual no Admin**
  - [x] Serviço `app/services/guide_service.py` com whitelist estrita de documentos, renderizador Markdown XSS-safe e extração ao vivo de regras
  - [x] 4ª aba **`Guia & Roadmap`** (`GET /dashboard/guide` e `GET /dashboard/guide/doc/{doc_key}`) com Visão & Regras, Linha do Tempo Fases 1–18, Leitor de Arquivos e Playbook copiável

- [x] **Fase 13: Segurança, Login, CSRF & Controle de Acesso Multi-Tenant** *(Concluída em produção: Render, RLS Supabase e backfill aplicados)*
  - [x] Login por sessão DB (`scrypt`, Admin Agência vs Operador Clínica com `TenantScope`) e proteção de todas as rotas `/`, `/dashboard/*`, `/leads`, `/metrics`, `/admin/*`
  - [x] Proteção CSRF pré-login e autenticada, validação *fail-closed* de `META_APP_SECRET` (`X-Hub-Signature-256`), hardening de webhooks/guardrails/áudio/WYSIWYG e `/admin/lgpd-cleanup`

- [x] **Fase 14: Notificações Ativas & Templates Meta (`131047`)** *(Concluída)*
  - [x] `NotificationService` conectado ao `MetaCloudGateway` para múltiplos `notification_phone`, com chaves por evento/clínica e trava dupla no Simulador `/chat`
  - [x] Suporte a Message Templates (`type="template"`), fallback automático em erro `131047` síncrono e assíncrono (`statuses[]`), auditoria `notification_logs` no painel e guia copy-paste de templates `UTILITY`

---

## Próximas Fases até Vários Clientes (Sob `/gsd-python-workflow`)

- [x] **Fase 15: Agendamento Real, Google Calendar & Lembretes** *(Concluída)*
  - [x] Provedores plugáveis (`GoogleCalendarProvider` via Service Account + `InternalCalendarProvider` / Agenda de Testes para `/chat`)
  - [x] Grade semanal estruturada por clínica + duração configurável por serviço e trava anti-alucinação de horários
  - [x] Pré-agendamento e remarcação pelo bot + aba `Agendamentos` com botão `Confirmar` (grava evento e envia confirmação WhatsApp com fallback `131047`)
  - [x] Lembretes automáticos 24h e 2h personalizáveis por clínica (eventos do bot + manuais da agenda via Template `UTILITY`, respostas do paciente e endpoint cron resiliente)

- [ ] **Fase 16: Infraestrutura Multi-Clientes Robusta (Multi-WABA, Mídia & Fila)** *(Prioridade 4 — Estabilidade)*
  - [ ] `meta_access_token` criptografado por clínica para clientes em Portfólios Meta separados
  - [ ] Processamento e envio de imagens/PDFs, debouncer/rate limit persistidos, purge LGPD automático, Render Starter e keepalive Supabase

- [ ] **Fase 17: Portal da Clínica, Chat Humano no Painel & Funil de ROI** *(Prioridade 5 — Retenção B2B)*
  - [ ] Resposta humana direto do painel via Meta API sem depender de celular físico
  - [ ] Funil Kanban de leads e relatório mensal automático de ROI por clínica

- [ ] **Fase 18: Escala Comercial da Agência (Custos, Cobrança & Auditoria)** *(Prioridade 6 — Escala Financeira)*
  - [ ] Medição de consumo e custo de tokens Gemini por clínica, planos e cobrança recorrente (Asaas/Stripe)
  - [ ] Logs de auditoria, alertas proativos de erro, backup automatizado e onboarding self-service
