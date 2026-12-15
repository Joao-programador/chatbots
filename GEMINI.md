# Contexto e Regras de Trabalho — Chatbots (Clinica WhatsApp Bot)

Este projeto opera no modo **`/gsd-python-workflow`**.

## 1. Leitura Obrigatória ao Iniciar Nova Conversa
Antes de propor mudanças, responder "o que fazemos agora?" ou editar código, leia nesta ordem:
1. `.planning/STATE.md` — estado atual do projeto, URLs de produção e backlog imediato. Este deve ser lido antes de cada ação.
2. `.planning/ROADMAP.md` — histórico de fases concluídas e próximas etapas.
3. `.planning/PROJECT.md` — arquitetura, rotas, guardrails e lições aprendidas (Meta Cloud API).

## 2. Fluxo de Execução (`/gsd-python-workflow`)
* Navegue rigorosamente pelo ciclo: **Discuss ➔ Plan (`implementation_plan.md`) ➔ Execute (`task.md`) ➔ Verify (`pytest` + `ruff` + servidor local clicável)**.
* **Transparência obrigatória:** Nunca altere arquivos, rode comandos ou crie planos sem antes explicar em linguagem natural e pedir confirmação do usuário.
* **Pilha Estrita Python-Only:** Proibido Node.js, `npm`, React, Next.js, Vue ou build tools JS. Use exclusivamente Python (FastAPI, SQLAlchemy, Pydantic, `google-genai`), Jinja2, HTMX e Tailwind CSS via CDN.

## 3. Segurança e Deploy
* **Nunca** exponha nem versione segredos (`.env` é ignorado pelo `.gitignore`; variáveis reais de produção ficam no painel **Environment** do Render).
* Após alterações aprovadas e verificadas (`.\venv\Scripts\python -m pytest -v` e `.\venv\Scripts\python -m ruff check .`), gerencie o versionamento via Git (`commit` + `push` na branch `main`, que faz deploy automático no Render).
