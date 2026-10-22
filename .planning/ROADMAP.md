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

- [ ] **Fase 3: Banco de Dados e Gestão de Leads**
  - [ ] SQLAlchemy (SQLite local / Postgres em produção)
  - [ ] Modelos de dados (Lead, Conversation, Message)
  - [ ] Coleta progressiva de dados e exportação de leads (CSV)

- [ ] **Fase 4: Transbordo Humano (Handoff) e Pausa**
  - [ ] Detecção de intenção de transbordo (reclamação, dor, negociação, pedido de atendente)
  - [ ] Pausa automática na intervenção humana (fromMe)
  - [ ] Comando de reativação

- [ ] **Fase 5: Suíte de Avaliação Automatizada**
  - [ ] 20 cenários de teste simulados (armadilhas médicas, preço fantasma, jailbreak)
  - [ ] Garantia de 100% de acerto nas restrições

- [ ] **Fase 6: Integração WhatsApp (Evolution API)**
  - [ ] Interface WhatsAppGateway e implementação EvolutionGateway
  - [ ] Webhook seguro com validação de segredo
  - [ ] Debounce de mensagens e transcrição de áudio

- [ ] **Fase 7: Deploy em Produção na Nuvem**
  - [ ] Configuração para Railway/Render via GitHub
  - [ ] Variáveis de ambiente de produção e Postgres

- [ ] **Fase 8: Endurecimento e Operação**
  - [ ] Rate limiting e mascaramento de dados (LGPD)
  - [ ] Manual de operação e checklist de onboard em 1 dia
