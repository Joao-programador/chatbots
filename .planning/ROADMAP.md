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
  - [x] Migração do banco de produção para **Supabase** (Session Pooler IPv4 `aws-2-us-east-1.pooler.supabase.com:5432`) após expiração do PostgreSQL Free de 30 dias no Render

- [x] **Fase 8: Endurecimento e Operação de Agência**
  - [x] Rate limiting em memória (`app/bot/rate_limiter.py`) contra spam/abuso de tokens
  - [x] Endpoints analíticos de métricas (`GET /metrics`, `GET /api/metrics`)
  - [x] Documentação operacional (`README.md`) e checklist (`docs/ONBOARDING_CHECKLIST.md`)

- [x] **Fase 9: API Oficial da Meta (WhatsApp Business Cloud API)**
  - [x] `MetaCloudGateway` (`app/whatsapp/meta.py`) com envio Graph API v21.0, download de mídia em 2 etapas e fallback BR 9º dígito (`131030`)
  - [x] `parse_meta_webhook`, `extract_meta_statuses` e `verify_meta_signature` (`app/whatsapp/meta_parser.py`)
  - [x] Rotas `GET /webhook/meta`, `POST /webhook/meta` e `GET /admin/meta-debug` em `app/main.py`
  - [x] Factory com seleção automática (`app/whatsapp/factory.py`) e testes completos em `tests/test_whatsapp_meta.py` (101 testes verdes)
  - [x] Produção ativa no Render com número brasileiro `+55 11 95258-5869` e token permanente de System User

---

## Próximas Fases (Sob `/gsd-python-workflow`)

- [x] **Fase 10: Fallback Resiliente do Gemini & Painel Operacional** *(Concluída e enviada para `main`)*
  - [x] Cadeia configurável de fallback Gemini (`GEMINI_FALLBACK_MODELS`, `gemini-4-hydrogen` / `gemini-3.5-flash-lite` / `gemini-3.1-flash-lite`), áudio com fallback, classificação estruturada de erros HTTP e sem multiplicação de retries
  - [x] Painel operacional HTMX/Tailwind (3 abas: `Operação ao Vivo`, `Leads`, `Clínica & Sandbox`), fila de transbordo, histórico completo, reativação com 1 clique, filtro multi-clínica e isolamento de sessões Sandbox
  - [x] Cobertura de testes expandida (`tests/test_llm_provider.py`, `tests/test_orchestrator.py`, `tests/test_dashboard.py`) + verificação `pytest` / `ruff` / navegador local

- [x] **Fase 11: Gestão Completa de Clínicas pela Tela & Multi-Tenant** *(Concluída e enviada para `main`)*
  - [x] Persistência de clínicas (`ClinicModel`) no banco (PostgreSQL/Supabase & SQLite) com seed automático idempotente de `clients/*.yaml` e auto-migração de schema (`additional_details`)
  - [x] Cadastro, edição, ativação/pausa, campo opcional de detalhes adicionais da clínica, serviços dinâmicos e editor popup WYSIWYG (barra em ícones + preview formatado) 100% pela interface HTMX
  - [x] Roteamento multi-clínica real no `/webhook/meta` por `meta_phone_number_id` usando token permanente global e sessões isoladas por clínica
