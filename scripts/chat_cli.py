"""Interactive terminal simulator for chatting with the clinic AI bot."""

import sys
from pathlib import Path

# Ensure UTF-8 output on Windows terminal
if sys.stdout.encoding != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

# Add project root to sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app.bot.clinic_config import load_clinic_config
from app.bot.orchestrator import ConversationOrchestrator
from app.config import settings


def main():
    """Run the interactive CLI chat loop."""
    print("=" * 65)
    print(" 🏥 SIMULADOR DE ATENDIMENTO WHATSAPP COM IA — CLÍNICAS")
    print("=" * 65)

    try:
        clinic_config = load_clinic_config()
    except Exception as e:
        print(f"❌ Erro ao carregar configurações da clínica: {e}")
        return

    print(f"📍 Clínica Ativa: {clinic_config.clinic.name}")
    print(f"🤖 Provedor de IA: {settings.llm_provider.upper()} ({settings.gemini_model})")
    print(f"📋 Serviços Cadastrados: {len(clinic_config.services)}")
    print("-" * 65)
    print("💡 Comandos especiais:")
    print("   - 'sair' ou 'parar': Encerra o atendimento (testa o opt-out)")
    print("   - 'reset' ou 'reiniciar': Reinicia a conversa do zero")
    print("=" * 65)
    print()

    orchestrator = ConversationOrchestrator(clinic_config=clinic_config)
    session_id = "cli_user"
    user_phone = "5511999998888"

    while True:
        try:
            user_input = input("\n👤 Você > ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\n👋 Encerrando simulador. Até logo!")
            break

        if not user_input:
            continue

        if user_input.lower() in {"exit", "quit", "fechar"}:
            print("👋 Encerrando simulador. Até logo!")
            break

        print("\n⏳ Pensando...")
        try:
            response = orchestrator.process_message(
                user_text=user_input,
                session_id=session_id,
                user_phone=user_phone,
            )
        except Exception as e:
            print(f"❌ Erro ao processar mensagem: {e}")
            continue

        print(f"\n🤖 Assistente > {response.reply}")

        # Bastidores / Inspeção de metadados
        handoff_badge = f"🚨 SIM ({response.handoff_reason})" if response.handoff else "NÃO"
        print("\n" + "─" * 45)
        print("🔍 [BASTIDORES]")
        print(f"   • Intenção: {response.intent}")
        print(f"   • Transbordo Humano: {handoff_badge}")
        lead = response.lead_fields
        print(
            f"   • Lead: Nome={lead.name or '-'} | Tel={lead.phone or '-'} (Confirmado: {lead.phone_confirmed}) | Serviço={lead.desired_service or '-'}"
        )
        print("─" * 45)

        if response.handoff:
            print("⚠️ [AVISO] Transbordo humano acionado! O bot foi pausado nesta conversa.")


if __name__ == "__main__":
    main()
