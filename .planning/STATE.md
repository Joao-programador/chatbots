# Estado Atual do Projeto

**Data:** 2026-10-20  
**Fase Atual:** Fase 2 — Cérebro no Terminal  
**Passo Atual:** Passo 2.2 — Schema JSON, Prompt Builder e Parser (Concluído)  
**Status:** Aguardando validação do usuário para avançar para o Passo 2.3  

## Últimas Ações Realizadas
- Criado o contrato JSON [app/bot/schemas.py](app/bot/schemas.py) (`LeadFields` e `BotResponse`).
- Criado o construtor de prompt blindado [app/bot/prompt_builder.py](app/bot/prompt_builder.py) incorporando as regras do YAML, proibição de invenção de preços, bloqueio médico, coleta de 1 dado por vez e proteção contra prompt injection.
- Criado o parser e fallback seguro [app/bot/parser.py](app/bot/parser.py).
- Criada a suíte de testes [tests/test_prompt_and_parser.py](tests/test_prompt_and_parser.py).
- Rodado `pytest` (11 testes 100% verdes) e `ruff` (zero erros).

## Próximo Passo
- Passo 2.3: Interface abstrata `LLMProvider` e implementação do `GeminiProvider` via SDK `google-genai` com `gemini-3.8-flash`.
