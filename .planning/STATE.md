# Estado Atual do Projeto

**Data:** 2026-10-22  
**Fase Atual:** Fase 2 — Cérebro no Terminal (Concluída com Sucesso!)  
**Passo Atual:** Passo 2.4 — Orquestrador, Simulador CLI e Web (Concluído)  
**Status:** Aguardando validação do usuário para iniciar o planejamento da Fase 3  

## Últimas Ações Realizadas
- Autenticação e integração real com o Google AI Studio via SDK oficial `google-genai`.
- Criado o Orquestrador de Conversa [app/bot/orchestrator.py](app/bot/orchestrator.py) com gestão de histórico (últimas N mensagens), detecção de opt-out ("parar"/"sair"), bloqueio de bot em handoff, 2 tentativas consecutivas sem entendimento acionando transbordo, e retry automático em falhas de JSON.
- Criado o simulador de terminal [scripts/chat_cli.py](scripts/chat_cli.py) com suporte a UTF-8/emojis.
- Criado o simulador de chat visual estilo WhatsApp na interface web em Python + HTMX + Tailwind em [http://127.0.0.1:8000](http://127.0.0.1:8000).
- Suíte completa de 23 testes automatizados rodando 100% verde (`pytest`).
- Código 100% formatado e validado com o `ruff`.
- Servidor FastAPI rodando em segundo plano.

## Próximo Passo
- Transição para a **Fase 3 (F3: Banco de Dados e Gestão de Leads)**:
  - Modelagem SQLAlchemy (`Lead`, `Conversation`, `Message`)
  - Salvamento automático de leads qualificados no banco SQLite local (com suporte a Postgres em produção)
  - Endpoint e script de exportação de leads para CSV (e opcional Google Sheets).
