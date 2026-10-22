# ROADMAP — Chatbot de Atendimento via WhatsApp com IA

## Visão Geral
MVP de uma agência de automação para atendimento de clínicas (estética/odontológica) via WhatsApp com IA no Brasil.

## Fases do Projeto

- [x] **Fase 1: Esqueleto do Projeto** (Concluída)
  - [x] Definição de requisitos e alinhamento inicial
  - [x] Passo 1.1: Ambiente virtual (venv), segurança (.env, .gitignore) e dependências
  - [x] Passo 1.2: Estrutura modular de pastas e app/config.py
  - [x] Passo 1.3: FastAPI, rota /health e Dashboard visual de status
  - [x] Passo 1.4: Testes automatizados (pytest), ruff, Git e servidor ativo

- [x] **Fase 2: Cérebro no Terminal** (Concluída)
  - [x] Interface abstrata LLMProvider e MockLLMProvider
  - [x] Implementação Gemini com suporte resiliente e fallback
  - [x] Carregamento e validação de clients/<nome>.yaml
  - [x] Prompt builder blindado contra alucinação e prompt injection
  - [x] Orquestrador de conversa (memória, opt-out, handoff por 2 falhas)
  - [x] Simulador interativo no terminal (scripts/chat_cli.py) e na Web (HTMX)

- [x] **Fase 3: Banco de Dados e Gestão de Leads** (Concluída)
  - [x] Passo 3.1: SQLAlchemy (SQLite local / Postgres em produção) e Modelos (Lead, Conversation, Message)
  - [x] Passo 3.2: Camada Repository, ciclo de vida do Lead, LGPD masking e rotina de purge
  - [x] Passo 3.3: Orquestrador persistente no banco de dados e teste de aceitação
  - [x] Passo 3.4: Exportação de leads (CSV Excel UTF-8 BOM), script CLI e tabela ao vivo no painel Web

- [x] **Fase 4: Transbordo Humano (Handoff) e Pausa** (Concluída)
  - [x] Passo 4.1: Detector determinístico de gatilhos (dor/urgência, reclamação, atendente, desconto)
  - [x] Passo 4.2: Pausa automática na intervenção humana (fromMe) e comando de reativação (#reativar)
  - [x] Passo 4.3: Controles interativos no simulador Web (HTMX) e suíte de testes de transbordo

- [x] **Fase 5: Suíte de Avaliação Automatizada** (Concluída)
  - [x] Guardrails determinísticos de entrada (Prompt Injection e Armadilhas Médicas) e saída (Bloqueio matemático de preços inventados)
  - [x] Transcrição multimodal de áudio com fallback educado e idempotência de mensagens duplicadas
  - [x] 22 cenários de avaliação simulados em `tests/test_evaluation_suite.py` (100% de aprovação)

- [x] **Fase 6: Integração WhatsApp (Evolution API)** (Concluída)
  - [x] Interface WhatsAppGateway e implementação EvolutionGateway (Evolution API v2)
  - [x] Webhook seguro `POST /webhook/evolution` com validação de segredo
  - [x] Debounce de mensagens em rajada e download/transcrição de áudio

- [x] **Fase 7: Deploy em Produção na Nuvem** (Concluída)
  - [x] Configuração para Railway (`railway.json`, `Procfile`) e Render (`render.yaml`) via GitHub
  - [x] Normalização automática de `DATABASE_URL` e driver `psycopg2-binary` para PostgreSQL

- [ ] **Fase 8: Endurecimento e Operação**
  - [ ] Rate limiting e mascaramento de dados (LGPD)
  - [ ] Manual de operação e checklist de onboard em 1 dia
