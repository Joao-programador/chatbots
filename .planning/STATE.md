# Estado Atual do Projeto (GSD State)

**Data:** 2026-12-13  
**Modo de Orquestração:** `/gsd-python-workflow` (Python + FastAPI + Jinja2 + HTMX + Tailwind CSS, Zero Node.js)  
**Marco Atual:** Fase 12 — Central de Conhecimento, Leitor de Documentos & Linha do Tempo Visual no Admin ✅  
**Próxima Etapa (GSD):** **Fase 13 — Segurança, Login & Controle de Acesso** (`Phase 1: Discuss`)  
**Status Técnico:** **Suíte `pytest -v` e `ruff check .` validados após Fase 12** | **Modelo padrão: `gemini-4-hydrogen` (`thinking_level=low`, fallback `gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`)** | **Deploy automático em `main` (Render + Supabase)**

---

## 🌐 Ambiente de Produção & Repositório (Sem Segredos)

* **Repositório GitHub:** `https://github.com/Joao-programador/chatbots` (branch `main`)
* **URL de Produção (Render):** `https://clinic-whatsapp-bot-rhus.onrender.com`
* **Healthcheck:** `https://clinic-whatsapp-bot-rhus.onrender.com/health` (`whatsapp_provider: MetaCloudGateway`)
* **Banco de Dados:** PostgreSQL no **Supabase** em produção (projeto `wcshnhgstlpcxqoaokwd`, `us-east-1`, via **Session Pooler** `aws-2-us-east-1.pooler.supabase.com:5432` configurado no `DATABASE_URL` do Render; `SQLite` local em `clinic_bot.db`)
* **Clínica Padrão:** `ACTIVE_CLIENT=clinica_exemplo` (`clients/clinica_exemplo.yaml` + tabela `clinics` no banco)
* **WhatsApp Oficial (Meta Cloud API v21.0):**
  * **App Meta:** `Bot Clinica` (`2467354040671164`)
  * **Portfólio / WABA (`Botnik`):** `2403700037109139`
  * **Número BR Conectado:** `+55 11 95258-5869` (`Phone Number ID`: `1476345708899398`, status `CONNECTED` e `VERIFIED`)
  * **Webhook Oficial:** `https://clinic-whatsapp-bot-rhus.onrender.com/webhook/meta`
  * **Diagnóstico em Memória:** `GET /admin/meta-debug?secret=<META_VERIFY_TOKEN>`

> ⚠️ **Regra de Segurança:** Tokens (`META_ACCESS_TOKEN`, `GEMINI_API_KEY`, `WEBHOOK_SECRET`, `META_VERIFY_TOKEN`) ficam **apenas** no `.env` local (ignorado pelo `.gitignore`) e nas variáveis `Environment` do Render. Nunca commitar segredos no Git.

---

## ✅ Marcos Recentes Concluídos (Fases 9 a 12)

1. **Fase 9 — API Oficial da Meta (WhatsApp Business Cloud API):**
   * `MetaCloudGateway` (`app/whatsapp/meta.py`), `meta_parser.py`, `/webhook/meta` e `/admin/meta-debug`.
   * Validado em produção com número BR `+55 11 95258-5869` e token permanente de System User.
   * Banco em produção migrado do Render Free Postgres (expiração 30 dias) para **Supabase Session Pooler IPv4**.
2. **Fase 10 — Fallback Resiliente Gemini & Painel Operacional:**
   * Cadeia `GEMINI_FALLBACK_MODELS` (`gemini-4-hydrogen` / `gemini-3.5-flash-lite` / `gemini-3.1-flash-lite`), áudio resiliente e classificação de erros HTTP.
   * Painel com fila priorizando transbordos, histórico completo, reativação com 1 clique, botão Zerar Memória da IA e filtro Sandbox.
3. **Fase 11 — Gestão Completa de Clínicas pela Tela & Multi-Tenant:**
   * Tabela `ClinicModel` no banco (`additional_details`, serviços dinâmicos, importação JSON, editor WYSIWYG em popup).
   * Roteamento multi-clínica real no `/webhook/meta` por `meta_phone_number_id`.
4. **Fase 12 — Central de Conhecimento & Roadmap no Admin:**
   * Criado `app/services/guide_service.py` com whitelist estrita de 7 documentos (`.env` bloqueado), renderizador Markdown XSS-safe, extrator ao vivo de regras/guardrails e linha do tempo visual Fases 1–18.
   * Adicionadas rotas `GET /dashboard/guide` e `GET /dashboard/guide/doc/{doc_key}` e a 4ª aba **`Guia & Roadmap`** no painel admin.

---

## 🔍 Backlog Estruturado até Vários Clientes (Fases 13 a 18)

1. **Fase 13 — Segurança, Login & Controle de Acesso:** Autenticação por sessão (Admin Agência vs Clínica isolada), CSRF em HTMX e validação obrigatória de `META_APP_SECRET` (`X-Hub-Signature-256`).
2. **Fase 14 — Notificações Ativas & Templates Meta (`131047`):** Disparar alertas reais via `MetaCloudGateway` para `notification_phone` em transbordos/leads qualificados e envio de Message Templates após janela de 24h.
3. **Fase 15 — Agendamento Real, Google Calendar & Lembretes:** Sugestão de horários reais sem alucinação e lembretes automáticos 24h/2h anti-no-show.
4. **Fase 16 — Infraestrutura Multi-Clientes Robusta:** Token criptografado por clínica (Multi-WABA), mídia/PDF multimodal, fila/rate limit persistidos, purge LGPD agendado, Render Starter (sem cold start) e keepalive Supabase.
5. **Fase 17 — Portal da Clínica, Chat Humano & Funil ROI:** Resposta humana direto do painel via Meta API, funil Kanban de leads e relatório mensal de ROI.
6. **Fase 18 — Escala Comercial da Agência:** Custo de tokens Gemini por clínica, planos/cobrança recorrente (Asaas/Stripe), auditoria, alertas de queda, backup automatizado e onboarding self-service.

---

## 🧭 Instrução para Próxima Conversa (Loop GSD)

Ao iniciar uma nova conversa para evoluir o projeto:
1. O agente deve ler `.planning/STATE.md`, `.planning/ROADMAP.md` e `.planning/PROJECT.md`.
2. Iniciar na **Phase 1: Discuss** do `/gsd-python-workflow` (por padrão sugerindo a **Fase 13 — Segurança & Login**, ou a fase que o usuário escolher pelo prompt copiado na aba `Guia & Roadmap`).
