# Estado Atual do Projeto (GSD State)

**Data:** 2026-12-15  
**Modo de Orquestração:** `/gsd-python-workflow` (Python + FastAPI + Jinja2 + HTMX + Tailwind CSS, Zero Node.js)  
**Marco Atual:** Fase 14 — Notificações Ativas & Templates Meta (`131047`) concluída ✅  
**Próxima Etapa (GSD):** **Fase 15 — Agendamento Real, Google Calendar & Lembretes** (`Phase 1: Discuss`)  
**Status Técnico:** **184 testes (`pytest -v`, incl. `test_notifications_and_templates.py`, `test_security_adversarial.py` e `test_auth_tenancy.py`) e `ruff check .` validados** | **Modelo padrão no código: `gemini-4-hydrogen` (`thinking_level=low`, fallback `gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`)** | **Deploy automático em `main` (Render + Supabase)**

---

## 🌐 Ambiente de Produção & Repositório (Sem Segredos)

* **Repositório GitHub:** `https://github.com/Joao-programador/chatbots` (branch `main`)
* **URL de Produção (Render):** `https://<seu-servico>.onrender.com`
* **Healthcheck:** `https://<seu-servico>.onrender.com/health` (`whatsapp_provider: MetaCloudGateway`)
* **Banco de Dados:** PostgreSQL no **Supabase** em produção (projeto `<supabase_project_ref>`, `us-east-1`, via **Session Pooler** `aws-2-us-east-1.pooler.supabase.com:5432` configurado no `DATABASE_URL` do Render; `SQLite` local em `clinic_bot.db`)
* **Clínica Padrão:** `ACTIVE_CLIENT=clinica_exemplo` (`clients/clinica_exemplo.yaml` + tabela `clinics` no banco)
* **WhatsApp Oficial (Meta Cloud API v21.0):**
  * **App Meta:** `Bot Clinica` (`<META_APP_ID>`)
  * **Portfólio / WABA:** `<META_WABA_ID>`
  * **Número BR Conectado:** `+55 11 90000-0000` (`Phone Number ID`: `<META_PHONE_NUMBER_ID>`, status `CONNECTED` e `VERIFIED`)
  * **Webhook Oficial:** `https://<seu-servico>.onrender.com/webhook/meta`
  * **Diagnóstico em Memória:** `GET /admin/meta-debug` (header `X-Admin-Token`)

> ⚠️ **Regra de Segurança:** Tokens (`META_ACCESS_TOKEN`, `META_APP_SECRET`, `GEMINI_API_KEY`, `WEBHOOK_SECRET`, `META_VERIFY_TOKEN`, `ADMIN_DEBUG_TOKEN`, `ADMIN_PASSWORD_HASH`, `SESSION_SECRET_KEY`) ficam **apenas** no `.env` local (ignorado pelo `.gitignore`) e nas variáveis `Environment` do Render. Nunca commitar segredos no Git.

---

## ✅ Marcos Recentes Concluídos (Fases 10 a 14)

1. **Fase 10 — Fallback Resiliente Gemini & Painel Operacional:**
   * Cadeia `GEMINI_FALLBACK_MODELS` (`gemini-4-hydrogen` / `gemini-3.5-flash-lite` / `gemini-3.1-flash-lite`), áudio resiliente e classificação de erros HTTP.
   * Painel com fila priorizando transbordos, histórico completo, reativação com 1 clique, botão Zerar Memória da IA e filtro Sandbox.
2. **Fase 11 — Gestão Completa de Clínicas pela Tela & Multi-Tenant:**
   * Tabela `ClinicModel` no banco (`additional_details`, serviços dinâmicos, importação JSON, editor WYSIWYG em popup).
   * Roteamento multi-clínica real no `/webhook/meta` por `meta_phone_number_id`.
3. **Fase 12 — Central de Conhecimento & Roadmap no Admin:**
   * Criado `app/services/guide_service.py` com whitelist estrita de documentos (`.env` bloqueado), renderizador Markdown XSS-safe, extrator ao vivo de regras/guardrails e linha do tempo visual Fases 1–18.
   * Adicionadas rotas `GET /dashboard/guide` e `GET /dashboard/guide/doc/{doc_key}` (restritas a `agency_admin`) e a 4ª aba **`Guia & Roadmap`** no painel admin.
4. **Fase 13 — Segurança, Login, CSRF & Multi-Tenancy (`SEC-01`–`SEC-18` / `MIG-01`–`MIG-07`):**
   * Autenticação com `hashlib.scrypt`, sessões DB (`users` + `user_sessions`), `__Host-clinic_session` em produção, rate limit de login (`429`), `HX-Redirect` e CSRF pré-login + autenticado (`X-CSRF-Token` / `_csrf_token`).
   * Isolamento multi-tenant via `TenantScope`, `/chat` isolado em `web_<slug>:u<user_id>:<suffix>`, pausa sem fallback de clínica inativa, HMAC Meta *fail-closed* (`X-Hub-Signature-256`), anti-CSV formula injection, sanitização Unicode/preços/áudio e `/admin/lgpd-cleanup`.
   * Implantado em produção com RLS habilitado nas 6 tabelas do Supabase (`anon`/`authenticated` revogados), variáveis de segurança no Render e backfill de `clinic_id` executado.
5. **Fase 14 — Notificações Ativas & Templates Meta (`131047`):**
   * `NotificationService` integrado ao `MetaCloudGateway` (`send_template_message`, fallback `131030` e fallback automático para `131047` tanto síncrono quanto assíncrono via `statuses[]` no `POST /webhook/meta`).
   * Suporte a múltiplos telefones em `notification_phone`, toggles por clínica (`notify_on_handoff`, `notify_on_qualified_lead`, `allow_simulator_notifications`, `notification_use_template_always`, templates customizados), trava dupla no `/chat`, auditoria persistida em `notification_logs` com `TenantScope` + LGPD purge e guia copy-paste dos 2 templates `UTILITY` (`alerta_transbordo_clinica` e `alerta_novo_lead_clinica`) na aba `Guia & Roadmap`.
   * **Ação pendente pós-deploy no Supabase:** executar `ALTER TABLE public.notification_logs ENABLE ROW LEVEL SECURITY; REVOKE ALL ON TABLE public.notification_logs FROM anon, authenticated;`.

---

## 🔍 Backlog Estruturado até Vários Clientes (Fases 15 a 18)

1. **Fase 15 — Agendamento Real, Google Calendar & Lembretes:** Sugestão de horários reais sem alucinação e lembretes automáticos 24h/2h anti-no-show.
2. **Fase 16 — Infraestrutura Multi-Clientes Robusta:** Token criptografado por clínica (Multi-WABA), mídia/PDF multimodal, fila/rate limit persistidos, purge LGPD agendado, Render Starter (sem cold start) e keepalive Supabase.
3. **Fase 17 — Portal da Clínica, Chat Humano & Funil ROI:** Resposta humana direto do painel via Meta API, funil Kanban de leads e relatório mensal de ROI.
4. **Fase 18 — Escala Comercial da Agência:** Custo de tokens Gemini por clínica, planos/cobrança recorrente (Asaas/Stripe), auditoria, alertas de queda, backup automatizado e onboarding self-service.

---

## 🧭 Instrução para Próxima Conversa (Loop GSD)

Ao iniciar uma nova conversa para evoluir o projeto:
1. O agente deve ler `.planning/STATE.md`, `.planning/ROADMAP.md` e `.planning/PROJECT.md`.
2. Iniciar na **Phase 1: Discuss** do `/gsd-python-workflow` (por padrão sugerindo a **Fase 15 — Agendamento Real, Agenda & Lembretes**, ou a fase que o usuário escolher pelo prompt copiado na aba `Guia & Roadmap`).
