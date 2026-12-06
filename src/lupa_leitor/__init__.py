"""Lupa Leitor — lê as gravações do sistema legado (SMI) nos gravadores Windows e as entrega à
Lupa: Estúdio, corte de clipe, heartbeat e config pela tela Gravadores.

Produto PRÓPRIO, separado do `lupa-recorder` (decisão de 01/12/2026): o gravador grava; o leitor
**só lê** — nunca altera, move ou apaga nada do legado. Mora no mesmo repositório só para
reaproveitar o núcleo já testado (catálogo, player, corte, conversa com a Lupa). Ver docs/leitor.md.
"""

__version__ = "0.1.15"
AGENTE = "lupa-leitor"
