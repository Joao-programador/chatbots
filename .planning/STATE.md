# Estado Atual do Projeto (GSD State)

**Data:** 2026-12-08  
**Modo de Orquestração:** `/gsd-python-workflow` (Python + FastAPI + Jinja2 + HTMX + Tailwind CSS, Zero Node.js)  
**Marco Concluído:** Fase 9 — Integração Oficial Meta WhatsApp Cloud API em Produção ✅  
**Fase Atual:** **Pronto para Fase 10 — Aprimoramentos Contínuos** (`Phase 1: Discuss`)  
**Status Técnico:** **101 testes passando (`pytest -v`)** | **`ruff check .` 100% limpo** | **Deploy ao vivo no Render funcionando no WhatsApp real**

---

## 🌐 Ambiente de Produção & Repositório (Sem Segredos)

* **Repositório GitHub:** `https://github.com/Joao-programador/chatbots` (branch `main`)
* **URL de Produção (Render):** `https://clinic-whatsapp-bot-rhus.onrender.com`
* **Healthcheck:** `https://clinic-whatsapp-bot-rhus.onrender.com/health` (`whatsapp_provider: MetaCloudGateway`)
* **Banco de Dados:** PostgreSQL no **Supabase** em produção (projeto `wcshnhgstlpcxqoaokwd`, `us-east-1`, via **Session Pooler** `aws-2-us-east-1.pooler.supabase.com:5432` configurado no `DATABASE_URL` do Render; `SQLite` local em `clinic_bot.db`)
* **Clínica Ativa:** `ACTIVE_CLIENT=clinica_exemplo` (`clients/clinica_exemplo.yaml` — *Clínica Sorriso & Estética*)
* **WhatsApp Oficial (Meta Cloud API v21.0):**
  * **App Meta:** `Bot Clinica` (`2467354040671164`)
  * **Portfólio / WABA (`Botnik`):** `2403700037109139`
  * **Número BR Conectado:** `+55 11 95258-5869` (`Phone Number ID`: `1476345708899398`, status `CONNECTED` e `VERIFIED`)
  * **Webhook Oficial:** `https://clinic-whatsapp-bot-rhus.onrender.com/webhook/meta`
  * **Diagnóstico em Memória:** `GET /admin/meta-debug?secret=<META_VERIFY_TOKEN>`

> ⚠️ **Regra de Segurança:** Tokens (`META_ACCESS_TOKEN`, `GEMINI_API_KEY`, `WEBHOOK_SECRET`, `META_VERIFY_TOKEN`) ficam **apenas** no `.env` local (ignorado pelo `.gitignore`) e nas variáveis `Environment` do Render. Nunca commitar segredos no Git.

---

## ✅ Últimas Ações Realizadas (Fases 8 e 9)

1. **Fase 8 — Endurecimento & Operação de Agência:**
   * Rate limiter anti-spam em memória (`app/bot/rate_limiter.py`).
   * Métricas consolidadas (`GET /metrics`, `GET /api/metrics`) e exportação CSV UTF-8 BOM (`GET /leads/export.csv`).
   * Documentação operacional (`README.md` e `docs/ONBOARDING_CHECKLIST.md`).
2. **Fase 9 — Migração da Evolution API para API Oficial da Meta:**
   * Criado [`app/whatsapp/meta.py`](../app/whatsapp/meta.py) (`MetaCloudGateway` herdando `WhatsAppGateway`, com fallback automático do 9º dígito BR para erro `131030` em sandbox e download de áudio em 2 etapas).
   * Criado [`app/whatsapp/meta_parser.py`](../app/whatsapp/meta_parser.py) (mensagens de texto, botões/listas interativas, áudio com separação `message_id` vs `media_id`, verificação HMAC `X-Hub-Signature-256` e `extract_meta_statuses`).
   * Atualizados [`app/config.py`](../app/config.py), [`app/whatsapp/factory.py`](../app/whatsapp/factory.py) e [`app/main.py`](../app/main.py) com rotas `GET /webhook/meta`, `POST /webhook/meta` e `GET /admin/meta-debug`.
   * Validado ponta a ponta no WhatsApp real com número brasileiro (`+55 11 95258-5869`) após resolver: expiração de token temporário (`code=190` -> substituído por Token Permanente de System User), inscrição `POST /{WABA_ID}/subscribed_apps` e bloqueio internacional `130497` (`+1 -> +55`) substituindo o número de teste US pelo chip BR.
   * Suíte expandida com [`tests/test_whatsapp_meta.py`](../tests/test_whatsapp_meta.py) (**101 testes passando**).
3. **Migração do Banco de Produção para o Supabase (2026-12-08):**
   * Após a expiração do PostgreSQL gratuito de 30 dias no Render (`clinic-bot-db`, que causava `Exited with status 3` no `init_db()`), o `DATABASE_URL` em produção foi migrado para o **Supabase** usando **Session Pooler IPv4** (`aws-2-us-east-1.pooler.supabase.com:5432`, usuário `postgres.wcshnhgstlpcxqoaokwd`).

---

## 🔍 Pontos Conhecidos & Backlog Sugerido para Próximas Fases

1. **Fallback real do Gemini (`app/llm/gemini_provider.py`):** Hoje, quando `GEMINI_MODEL=gemini-3.5-flash-lite` retorna `503 Service Unavailable`, o `fallback_model` padrão também é `gemini-3.5-flash-lite` (impedindo troca de modelo). Ajustar fallback automático para `gemini-3.8-flash` (e vice-versa).
2. **Notificação real de Transbordo (`NotificationService`):** Enviar alerta automático no WhatsApp do responsável da clínica (`notification_phone`) usando `MetaCloudGateway` / template quando houver handoff (`dor/urgência`, `reclamação`, `desconto`, `pedido humano`).
3. **Suporte a Templates Meta (`131047`):** Se um paciente ficar >24h sem interagir, suportar envio de template aprovado para reengajamento ou avisos.
4. **Painel Admin / Multi-Clínica na Web (`HTMX`):** Exibir métricas da agência, troca/gestão visual de clínicas (`clients/*.yaml`), histórico de conversas e reativação com 1 clique no dashboard `/` (hoje focado no simulador + leads).
5. **Cold Start no Render Free / Keepalive ou Upgrade:** Em plano gratuito, o Render hiberna após inatividade (atrasando a 1ª requisição ~30–50s); monitorar necessidade de plano Starter ou ping leve se aplicável.
6. **Pausa por Inatividade no Supabase Free (7 dias):** Projetos gratuitos do Supabase pausam após 7 dias seguidos sem nenhuma consulta ao banco; observar que `/health` não acessa o banco (apenas `/`, `/metrics` e webhooks).

---

## 🧭 Instrução para Próxima Conversa (Loop GSD)

Ao iniciar uma nova conversa para evoluir o projeto:
1. O agente deve ler `.planning/STATE.md`, `.planning/ROADMAP.md` e `.planning/PROJECT.md`.
2. Iniciar na **Phase 1: Discuss** do `/gsd-python-workflow`: perguntar ao usuário quais aprimoramentos deseja priorizar na Fase 10, alinhar requisitos antes de criar `implementation_plan.md` (Phase 2), executar (Phase 3) e verificar com `pytest` + `ruff` + servidor local clicável (Phase 4).
