# 🚀 Manual & Checklist de Onboarding de Nova Clínica (Operação de Agência)

Este documento é o seu **Procedimento Operacional Padrão (SOP)** para implantar o Assistente Virtual de WhatsApp em uma nova clínica estética ou odontológica em **menos de 1 hora**, com segurança clínica, jurídica e técnica.

---

## 📋 Visão Geral do Tempo de Implantação

| Etapa | Descrição | Tempo Estimado |
| :--- | :--- | :--- |
| **Etapa 1** | Coleta de Dados com o Cliente (Briefing da Clínica) | 15 min |
| **Etapa 2** | Criação e Validação do Arquivo YAML (`clients/<clinica>.yaml`) | 15 min |
| **Etapa 3** | Conexão do WhatsApp e Webhook (Evolution API + Render) | 15 min |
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
- [ ] **2.2.** Preencha os dados da clínica seguindo as **Regras de Ouro de Preços**:
  * **Quando a clínica divulga o valor exato:**
    ```yaml
    - name: "Limpeza Dental (Profilaxia)"
      category: "Odontologia Preventiva"
      description: "Remoção de placa e tártaro com ultrassom e jato de bicarbonato."
      duration_minutes: 45
      price: "R$ 180,00"
      price_note: "Valor fixo da sessão."
    ```
  * **Quando o valor depende de avaliação (Conselho Federal de Odontologia / Medicina):**
    ```yaml
    - name: "Implante Dentário"
      category: "Implantodontia"
      description: "Reabilitação com pino de titânio de alta biocompatibilidade."
      duration_minutes: 60
      price: null
      price_note: "O valor exato requer avaliação clínica e de exames com o especialista."
    ```
    > ⚠️ **Importante:** Sempre que `price` for `null`, nossa trava matemática (`enforce_price_guardrail`) garante que a IA **jamais invente ou estime valores em R$**, convidando o paciente para agendar uma avaliação.

- [ ] **2.3.** Teste localmente se o arquivo YAML não possui erros de digitação:
  ```powershell
  .\venv\Scripts\python -c "from app.bot.clinic_config import load_clinic_config; cfg = load_clinic_config('clients/clinica_nova.yaml'); print('YAML OK:', cfg.clinic.name)"
  ```

---

## Etapa 3: Deploy e Conexão com o WhatsApp (Render + Evolution API v2)

- [ ] **3.1. Subir o arquivo YAML para o GitHub:**
  ```powershell
  git add clients/clinica_nova.yaml
  git commit -m "feat(client): adicionar configuracao da clinica nova"
  git push origin main
  ```
- [ ] **3.2. Configurar as Variáveis de Ambiente no Painel do Render (`Environment`):**
  | Variável | Valor Recomendado |
  | :--- | :--- |
  | `CLINIC_CONFIG_PATH` | `clients/clinica_nova.yaml` |
  | `LLM_PROVIDER` | `gemini` |
  | `GEMINI_API_KEY` | `AIzaSy...` *(sua chave do Google AI Studio)* |
  | `GEMINI_MODEL` | `gemini-2.5-flash` |
  | `WEBHOOK_SECRET` | Uma senha forte (ex: `segredo_clinica_2026_x9a`) |
  | `EVOLUTION_API_URL` | URL do seu servidor Evolution API (ex: `https://evo.suaagencia.com.br`) |
  | `EVOLUTION_API_KEY` | Global API Key ou Token da Instância da Evolution API |
  | `EVOLUTION_INSTANCE_NAME` | Nome da instância criada (ex: `clinica_nova`) |

- [ ] **3.3. Configurar o Webhook na Evolution API v2:**
  No painel da Evolution API (ou via requisição de configuração da instância):
  * **Webhook URL:**
    ```text
    https://<seu-servico>.onrender.com/webhook/evolution?secret=<SEU_WEBHOOK_SECRET>
    ```
  * **Webhook Enabled:** `true`
  * **Webhook By Events:** `false`
  * **Eventos Marcardos:** Marque **`MESSAGES_UPSERT`** (mensagens recebidas e enviadas).

- [ ] **3.4. Conectar o QR Code do WhatsApp da Clínica:**
  * Gere o QR Code na Evolution API e peça para a recepcionista ler em **WhatsApp > Aparelhos Conectados > Conectar um aparelho**.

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
