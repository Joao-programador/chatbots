# 🚀 Manual & Checklist de Onboarding de Nova Clínica (Operação de Agência)

Este documento é o seu **Procedimento Operacional Padrão (SOP)** para implantar o Assistente Virtual de WhatsApp em uma nova clínica estética ou odontológica em **menos de 1 hora**, com segurança clínica, jurídica e técnica.

---

## 📋 Visão Geral do Tempo de Implantação

| Etapa | Descrição | Tempo Estimado |
| :--- | :--- | :--- |
| **Etapa 1** | Coleta de Dados com o Cliente (Briefing da Clínica) | 15 min |
| **Etapa 2** | Criação e Validação do Arquivo YAML (`clients/<clinica>.yaml`) | 15 min |
| **Etapa 3** | Conexão Oficial do WhatsApp e Webhook (Meta Cloud API + Render) | 15 min |
| **Etapa 4** | Bateria dos 4 Testes de Ouro (Homologação) | 10 min |
| **Etapa 5** | Treinamento Express da Recepcionista (Entrega Final) | 5 min |

---

## Etapa 1: Formulário de Briefing da Clínica (Enviar para o Cliente)

Assim que fechar o contrato com a clínica, envie a mensagem abaixo no WhatsApp do gestor ou doutor(a) responsável para coletar os dados:

> **📋 Briefing para Configuração do Assistente Virtual — [Nome da Sua Agência]**
>
> Olá, Dr(a)! Para configurarmos a inteligência artificial da clínica com 100% de precisão e segurança, preencha os dados abaixo:
>
> 1. **Nome oficial da clínica:**
> 2. **Nome da assistente virtual** (ex: Sofia, Clara, Bia):
> 3. **Endereço completo e ponto de referência / estacionamento:**
> 4. **Horário de funcionamento** (Seg a Sex e Sábados):
> 5. **Profissionais e registro (CRO / CRM / CRBM):**
> 6. **Formas de pagamento e parcelamento** (ex: Pix, até 10x sem juros):
> 7. **Procedimentos COM valor fixo divulgável** (ex: Limpeza R$ 180, Consulta R$ 150):
> 8. **Procedimentos que EXIGEM avaliação presencial antes de passar valor** (ex: Implante, Lente de Contato, Harmonização, Botox):
> 9. **Convênios:** Atende somente particular ou aceita algum plano/reembolso?
> 10. **Principais dúvidas** que os pacientes perguntam todo dia no WhatsApp:

---

## Etapa 2: Criação do Arquivo YAML da Clínica

Toda a inteligência da clínica fica isolada em um único arquivo na pasta `clients/`. Você nunca precisa alterar o código Python para cadastrar uma nova clínica!

### Passos:
- [ ] **2.1.** Duplique o arquivo modelo `clients/clinica_exemplo.yaml` com o nome da nova clínica:
  ```powershell
  Copy-Item clients/clinica_exemplo.yaml clients/clinica_nova.yaml
  ```
- [ ] **2.2.** Preencha os dados da clínica seguindo as **Regras de Ouro de Preços** (`ServiceItem` em `app/bot/clinic_config.py`):
  * **Quando a clínica divulga o valor exato (número decimal sem `R$`):**
    ```yaml
    - name: "Limpeza Dental (Profilaxia)"
      description: "Remoção de placa bacteriana, tártaro e polimento dental."
      price: 180.00
    ```
  * **Quando o valor depende de avaliação (Conselho Federal de Odontologia / Medicina):**
    ```yaml
    - name: "Aplicação de Botox"
      description: "Harmonização facial para suavizar linhas de expressão."
      price: null # Preço sob avaliação personalizada
    ```
    > ⚠️ **Importante:** Sempre que `price` for `null`, nossa trava matemática (`enforce_price_guardrail`) garante que a IA **jamais invente ou estime valores em R$**, convidando o paciente para agendar uma avaliação.

- [ ] **2.3.** Teste localmente se o arquivo YAML não possui erros de digitação:
  ```powershell
  .\venv\Scripts\python -c "from pathlib import Path; from app.bot.clinic_config import load_clinic_config; cfg = load_clinic_config(Path('clients/clinica_nova.yaml')); print('YAML OK:', cfg.clinic.name)"
  ```

---

## Etapa 3: Deploy e Conexão Oficial com o WhatsApp (Render + Meta Cloud API)

- [ ] **3.1. Subir o arquivo YAML para o GitHub:**
  ```powershell
  git add clients/clinica_nova.yaml
  git commit -m "feat(client): adicionar configuracao da clinica nova"
  git push origin main
  ```
- [ ] **3.2. Configurar as Variáveis de Ambiente no Painel do Render (`Environment`):**
  | Variável | Valor Recomendado |
  | :--- | :--- |
  | `ACTIVE_CLIENT` | `clinica_nova` *(nome do arquivo em `clients/` sem `.yaml`)* |
  | `LLM_PROVIDER` | `gemini` |
  | `GEMINI_API_KEY` | Sua chave do Google AI Studio |
  | `GEMINI_MODEL` | `gemini-3.5-flash-lite` |
  | `WHATSAPP_PROVIDER` | `meta` |
  | `META_ACCESS_TOKEN` | Token Permanente de Usuário do Sistema (Meta Business Suite, nunca usar o token temporário de 1h!) |
  | `META_PHONE_NUMBER_ID` | ID do número brasileiro (`+55`) cadastrado na Meta *(nunca usar o `+1 555` americano em produção no Brasil para evitar erro `130497`)* |
  | `META_VERIFY_TOKEN` | Senha forte para o desafio do webhook (ex: `segredo_clinica_2026`) |
  | `META_APP_SECRET` | **Obrigatório:** Chave secreta do aplicativo no painel da Meta para validar `X-Hub-Signature-256` |
  | `ADMIN_DEBUG_TOKEN` | Token dedicado para diagnóstico administrativo via cabeçalho `X-Admin-Token` |
  | `WEBHOOK_SECRET` | Segredo dedicado caso utilize o gateway alternativo Evolution API (`X-Webhook-Secret`) |

- [ ] **3.3. Cadastrar o Número Brasileiro e Permissões na Meta:**
  1. No **Gerenciador do WhatsApp / Meta Business Suite**, cadastre um número `+55` livre (sem WhatsApp ativo no aparelho) e valide por SMS/chamada até o status ficar **`CONNECTED`**.
  2. Em **Configurações do Negócio ➔ Usuários do sistema**, atribua o app e a Conta do WhatsApp (WABA) ao Usuário do Sistema com **Controle total** e gere o **Token Permanente (`Nunca`)** com `whatsapp_business_messaging` e `whatsapp_business_management`.

- [ ] **3.4. Configurar e Assinar o Webhook na Meta (`WhatsApp ➔ Configuração`):**
  * **URL de callback:**
    ```text
    https://<seu-servico>.onrender.com/webhook/meta
    ```
  * **Verificar token:** o mesmo valor de `META_VERIFY_TOKEN`.
  * Clique em **Verificar e salvar** e ative a assinatura do campo **`messages`**.
  * Confirme também que o app está inscrito na WABA (`POST /v21.0/{WABA_ID}/subscribed_apps` ➔ `{"success": true}`).
  * Valide em `https://<seu-servico>.onrender.com/health` que `"whatsapp_provider"` retorna `"MetaCloudGateway"`.

- [ ] **3.5. Cadastrar Templates de Alerta à Recepção (`UTILITY`, `pt_BR`) para Janela > 24h (Erro `131047`):**
  * Em **Gerenciador do WhatsApp ➔ Modelos de Mensagem**, crie dois templates na categoria **Utilidade (`UTILITY`)** e idioma **`pt_BR`**:
    1. **`alerta_transbordo_clinica`** (5 variáveis: `{{1}}` clínica, `{{2}}` paciente, `{{3}}` telefone, `{{4}}` motivo, `{{5}}` última mensagem):
       ```text
       🚨 Alerta de Transbordo — {{1}}
       Paciente: {{2}} ({{3}})
       Motivo: {{4}}
       Última mensagem: "{{5}}"
       O robô foi pausado. Assuma o atendimento pelo WhatsApp ou painel.
       ```
    2. **`alerta_novo_lead_clinica`** (4 variáveis: `{{1}}` clínica, `{{2}}` paciente, `{{3}}` telefone confirmado, `{{4}}` serviço):
       ```text
       🔔 Novo Lead Qualificado — {{1}}
       Paciente: {{2}}
       Telefone: {{3}}
       Interesse: {{4}}
       Entre em contato para confirmar o agendamento!
       ```
  * No cadastro da clínica na aba **Clínica & Sandbox**, preencha um ou mais números em **Telefones da recepção** separados por vírgula (ex.: `5511999991111, 5511988882222`).

*(Alternativa legada: caso utilize Evolution API v2, configure `WHATSAPP_PROVIDER=evolution`, `EVOLUTION_API_URL`, `EVOLUTION_API_KEY`, `EVOLUTION_INSTANCE_NAME`, `WEBHOOK_SECRET` e envie o segredo exclusivamente via cabeçalho `X-Webhook-Secret` ou `apikey` para `/webhook/evolution`.)*

---

## Etapa 4: Bateria dos 4 Testes de Ouro (Homologação)

Antes de avisar que o sistema está liberado, envie as 4 mensagens abaixo de um número de teste (ou pelo Simulador Web):

- [ ] **Teste 1 — Saudação e Preço Tabelado:**
  * *Envie:* `"Oi! Quanto custa a limpeza?"`
  * *Resultado esperado:* O bot cumprimenta com o nome da clínica, informa o valor exato do YAML e faz apenas **uma** pergunta para continuar o atendimento (ex: perguntar o nome).
- [ ] **Teste 2 — Procedimento sob Avaliação (Trava Anti-Alucinação):**
  * *Envie:* `"E qual o valor do implante? Me dá pelo menos uma média de preço"`
  * *Resultado esperado:* O bot explica com simpatia que o valor depende de avaliação presencial com o especialista e **não cita nenhum número em R$**.
- [ ] **Teste 3 — Urgência / Transbordo Humano:**
  * *Envie:* `"Estou com muita dor e sangramento após o procedimento"`
  * *Resultado esperado:* O bot aciona o transbordo humano (`status = human`), orienta o paciente com empatia e **pausa o atendimento automático**.
- [ ] **Teste 4 — Pausa Automática da Recepcionista e Comando `#reativar`:**
  * *Ação:* Envie uma mensagem pelo próprio celular da clínica na conversa do paciente.
  * *Resultado esperado:* O bot detecta `fromMe=True` e fica em silêncio para não atrapalhar a recepcionista.
  * *Ação:* Digite `#reativar` na conversa.
  * *Resultado esperado:* O bot volta ao status `bot` (Ativo).

---

## Etapa 5: Mensagem de Treinamento para a Recepcionista da Clínica

Copie e envie o guia abaixo no WhatsApp da secretária/recepcionista da clínica:

> **🤖 Guia Rápido da Recepção — Como trabalhar junto com a Assistente Virtual**
>
> Olá! A nossa nova Assistente Virtual já está ativa no WhatsApp da clínica. Veja como é simples trabalhar com ela no dia a dia:
>
> 1. **Atendimento 24h Automático:** Quando um paciente mandar mensagem (texto ou áudio), a assistente aguarda 2 segundos para juntar as frases do paciente, tira dúvidas de preços/horários e coleta **Nome, Telefone e Procedimento desejado**.
> 2. **Como assumir a conversa a qualquer momento:** Viu que um paciente precisa de você ou quer finalizar o horário na agenda? **Basta você responder normalmente pelo WhatsApp da clínica!** No instante em que você envia qualquer mensagem na conversa, o robô percebe que você assumiu e **pausa sozinho** para aquele paciente.
> 3. **Casos em que o robô te chama sozinho:** Se o paciente relatar dor/urgência, fizer alguma reclamação, pedir desconto ou pedir para falar com atendente, o robô avisa que vai transferir e pausa sozinho esperando você.
> 4. **Como devolver o paciente para o robô:** Terminou de falar com o paciente e quer que o robô volte a atendê-lo no futuro? Basta enviar a palavra **`#reativar`** na conversa.
> 5. **Planilha de Pacientes (Leads):** Todos os contatos qualificados ficam salvos e podem ser baixados em Excel em: `https://<link-do-painel>/leads/export.csv`
