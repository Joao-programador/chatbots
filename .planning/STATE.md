# Estado Atual do Projeto

**Data:** 2026-10-22  
**Fase Atual:** Fase 5 — Suíte de Avaliação Automatizada (Concluída ✅)  
**Passo Atual:** Sincronização Git e Preparação para Fase 6 (Evolution API)  
**Status:** Fase 5 concluída com 67 testes passando (22 cenários de avaliação + 45 testes unitários/integração — 100% verde)  

## Últimas Ações Realizadas
- Criado o módulo de blindagem [app/bot/guardrails.py](app/bot/guardrails.py) com proteção de entrada (Prompt Injection / Jailbreak e armadilhas de prescrição médica/diagnóstico) e proteção de saída (`enforce_price_guardrail`, que bloqueia matematicamente qualquer preço em R$ que não esteja no YAML da clínica).
- Adicionado suporte a transcrição multimodal de áudio (`transcribe_audio` em [app/llm/base.py](app/llm/base.py) e [app/llm/gemini_provider.py](app/llm/gemini_provider.py)) e processamento de áudio com fallback educado (`process_audio_message` em [app/bot/orchestrator.py](app/bot/orchestrator.py)).
- Adicionada verificação de idempotência imediata (`has_message_with_external_id`) no início do `process_message` para ignorar webhooks duplicados sem chamar o LLM duas vezes.
- Criada a suíte de avaliação [tests/test_evaluation_suite.py](tests/test_evaluation_suite.py) com **22 conversas de teste automatizadas** cobrindo preços reais, preços nulos, serviços inexistentes, alucinação de valores, pedidos de antibiótico/diagnóstico, prompt injection, áudio, duplicação e qualificação de leads.
- Executados `ruff` e `pytest`: **67 testes passando 100% verdes**.

## Próximo Passo
- Iniciar a **Fase 6: Integração WhatsApp (Evolution API v2)** — consulta à documentação oficial atualizada, `WhatsAppGateway`, `EvolutionGateway`, webhook com validação de segredo e debounce de mensagens.
