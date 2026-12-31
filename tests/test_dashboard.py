"""Página de resultados (agent/dashboard.py + agent/templates/dashboard.html): a aba Ficha e a
página montada com as duas abas.

O template é renderizado direto pelo Jinja, sem subir o app (importar agent.app liga o Sentry).
"""
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fastapi.templating import Jinja2Templates

from agent.dashboard import build_dashboard_context, mask_phone

templates = Jinja2Templates(directory="agent/templates")


def render(context: dict) -> str:
    return templates.get_template("dashboard.html").render(**context)


# ---------------------------------------------------------------- ficha

def test_ficha_lista_os_planos_com_os_exercicios_na_ordem(db, user, make_plan):
    make_plan("Peito", [("Supino reto", 4), ("Crucifixo", 3)])
    make_plan("Perna", [("Agachamento livre", 5)])

    ficha = build_dashboard_context(db, user)["ficha"]

    assert ficha == [
        {"name": "Peito", "total_sets": 7, "exercises": [
            {"name": "Supino reto", "target_sets": 4},
            {"name": "Crucifixo", "target_sets": 3},
        ]},
        {"name": "Perna", "total_sets": 5, "exercises": [
            {"name": "Agachamento livre", "target_sets": 5},
        ]},
    ]


def test_ficha_nao_mostra_plano_excluido(db, user, make_plan):
    make_plan("Peito", [("Supino reto", 4)])
    antigo = make_plan("Costas", [("Remada curvada", 3)])
    antigo.archived_at = datetime.now(timezone.utc)
    db.flush()

    assert [p["name"] for p in build_dashboard_context(db, user)["ficha"]] == ["Peito"]


def test_ficha_aparece_mesmo_sem_nenhum_treino(db, user, make_plan):
    """Quem só montou o plano ainda não tem resultados, mas já tem ficha."""
    make_plan("Peito", [("Supino reto", 4)])

    context = build_dashboard_context(db, user)

    assert context["has_data"] is False
    assert [p["name"] for p in context["ficha"]] == ["Peito"]


def test_ficha_so_mostra_os_planos_do_proprio_usuario(db, make_user, make_plan):
    dono, outro = make_user(), make_user()
    make_plan("Peito", [("Supino reto", 4)], owner=dono)

    assert build_dashboard_context(db, outro)["ficha"] == []
    assert len(build_dashboard_context(db, dono)["ficha"]) == 1


# ---------------------------------------------------------------- página

def test_menu_tem_so_home_e_ficha(db, user, make_plan):
    html = render(build_dashboard_context(db, user))

    menu = html.split('<nav class="drawer"')[1].split("</nav>")[0]
    assert menu.count("<a ") == 2
    assert 'href="#home"' in menu and 'href="#ficha"' in menu


def test_pagina_com_treinos_tem_todos_os_resultados_e_a_ficha(db, user, make_plan, start_workout, log):
    plano = make_plan("Peito", [("Supino reto", 4), ("Crucifixo", 3)])
    ws = start_workout(plano)
    log(ws, "Supino reto", (80, 10), (80, 8))

    html = render(build_dashboard_context(db, user))

    # os resultados de antes continuam todos lá
    for secao in ('id="recente"', 'id="calendario"', 'id="progresso"', 'id="ranking"'):
        assert secao in html
    # e a ficha, com os dois exercícios do plano
    ficha = html.split('id="view-ficha"')[1]
    assert "Supino reto" in ficha and "Crucifixo" in ficha and "7 séries no total" in ficha


def test_ficha_vazia_sugere_criar_um_plano(db, user):
    html = render(build_dashboard_context(db, user))

    ficha = html.split('id="view-ficha"')[1]
    assert "Você ainda não tem planos cadastrados" in ficha


def test_nomes_vindos_do_usuario_sao_escapados(db, user, make_plan):
    make_plan("<script>alert(1)</script>", [("Supino reto", 4)])

    html = render(build_dashboard_context(db, user))

    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


# ---------------------------------------------------------------- compartilhar (PDF)

def botoes_de_compartilhar(html: str) -> list[str]:
    return [b.split('"')[0] for b in html.split('data-share="')[1:]]


def test_as_duas_abas_tem_compartilhar(db, user, make_plan, start_workout, log):
    plano = make_plan("Peito", [("Supino reto", 4)])
    log(start_workout(plano), "Supino reto", (80, 10))

    assert botoes_de_compartilhar(render(build_dashboard_context(db, user))) == ["home", "ficha"]


def test_sem_nada_pra_mostrar_nao_tem_compartilhar(db, user):
    """Sem treino nem plano, as duas abas estão vazias: não há o que mandar pro amigo."""
    assert botoes_de_compartilhar(render(build_dashboard_context(db, user))) == []


def test_so_com_plano_compartilha_so_a_ficha(db, user, make_plan):
    make_plan("Peito", [("Supino reto", 4)])

    assert botoes_de_compartilhar(render(build_dashboard_context(db, user))) == ["ficha"]


# ---------------------------------------------------------------- privacidade da página

@pytest.mark.parametrize("telefone, esperado", [
    ("5586999990001", "(86) 9••••-0001"),   # celular (9 dígitos)
    ("558632210001", "(86) ••••-0001"),     # fixo (8 dígitos)
    ("14155550123", "••••0123"),            # fora do Brasil: só o final
    ("", "••••"),
    (None, "••••"),
])
def test_telefone_aparece_mascarado(telefone, esperado):
    assert mask_phone(telefone) == esperado


def test_pagina_nao_mostra_o_telefone_inteiro(db, user, make_plan, start_workout, log):
    log(start_workout(make_plan()), "Agachamento livre", (60, 10))

    html = render(build_dashboard_context(db, user))

    assert user.phone_number not in html
    assert mask_phone(user.phone_number) in html


@pytest.mark.parametrize("com_treino", [False, True])
def test_pagina_nao_carrega_nada_de_outro_site(db, user, make_plan, start_workout, log, com_treino):
    """Script, fonte ou CSS de fora roda/carrega na página que tem os dados da pessoa (e o site de
    fora recebe o IP dela). Só são permitidos links pro próprio site, que não carregam nada sozinhos."""
    if com_treino:
        log(start_workout(make_plan()), "Agachamento livre", (60, 10))

    html = render(build_dashboard_context(db, user))

    externos = {u for u in re.findall(r"https?://[^\s\"'<>)]+", html) if not u.startswith("https://arnaldogymai.com")}
    assert externos == set()


@pytest.mark.parametrize("arquivo", ["html2canvas.min.js", "jspdf.umd.min.js", "fonts/inter-latin.woff2",
                                     "fonts/Inter-OFL.txt", "chart.umd.min.js"])
def test_arquivos_servidos_localmente_existem(arquivo):
    """O template aponta pra /static/...: o arquivo precisa estar no repositório."""
    assert (Path("agent/static") / arquivo).stat().st_size > 0
