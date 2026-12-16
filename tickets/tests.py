import logging
import os
from django.conf import settings
from django.test import TestCase, Client, SimpleTestCase, RequestFactory, override_settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.http import Http404, HttpResponse
from django.urls import reverse
from unittest.mock import patch
from django.core import mail
from django.core.cache import cache
from django.apps import apps as django_apps
from .models import (
    Ticket, TicketInteracao, Ambiente, Notificacao, Area, Cliente, EmailPendente,
    ModoManutencao, TicketAnexo, InteracaoAnexo,
)
from .forms import TicketForm
from .services import MaximoSenderService, NotificationService
from tickets.views import _tickets_visiveis_cliente, _usuario_tem_acesso_ticket
from tickets.middleware import RequestLogMiddleware
from tickets import audit, logtail


class AuditHelperTest(SimpleTestCase):
    def test_registrar_formata_usuario_e_acao(self):
        class FakeUser:
            username = "gu.falci"
        with self.assertLogs("portal.audit", level="INFO") as cm:
            audit.registrar(FakeUser(), "criou Ticket #1234")
        self.assertIn("user=gu.falci criou Ticket #1234", cm.output[0])

    def test_registrar_usuario_anonimo(self):
        with self.assertLogs("portal.audit", level="INFO") as cm:
            audit.registrar(None, "acao qualquer")
        self.assertIn("user=anon acao qualquer", cm.output[0])


class RequestLogMiddlewareTest(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _run(self, request):
        mw = RequestLogMiddleware(lambda req: __import__("django.http", fromlist=["HttpResponse"]).HttpResponse(status=200))
        return mw(request)

    def test_loga_request_normal(self):
        request = self.factory.get("/meus-tickets/")
        request.user = AnonymousUser()
        with self.assertLogs("portal.http", level="INFO") as cm:
            self._run(request)
        linha = cm.output[0]
        self.assertIn("GET", linha)
        self.assertIn("/meus-tickets/", linha)
        self.assertIn("anon", linha)
        self.assertIn("200", linha)

    def _linha_com_x_real_ip(self):
        request = self.factory.get(
            "/env.js", REMOTE_ADDR="127.0.0.1", HTTP_X_REAL_IP="203.0.113.9"
        )
        request.user = AnonymousUser()
        with self.assertLogs("portal.http", level="INFO") as cm:
            self._run(request)
        return cm.output[0]

    @override_settings(AXES_CONFIAR_X_REAL_IP=True)
    def test_loga_ip_do_cliente(self):
        self.assertIn("user=anon ip=203.0.113.9 200", self._linha_com_x_real_ip())

    @override_settings(AXES_CONFIAR_X_REAL_IP=False)
    def test_sem_flag_nao_loga_ip_forjavel(self):
        self.assertIn("user=anon ip=127.0.0.1 200", self._linha_com_x_real_ip())

    def test_ignora_estaticos(self):
        request = self.factory.get("/static/css/app.css")
        request.user = AnonymousUser()
        with self.assertRaisesMessage(AssertionError, "no logs"):
            with self.assertLogs("portal.http", level="INFO"):
                self._run(request)

    def test_nao_vaza_dados_sensiveis(self):
        request = self.factory.post("/login/", data={"password": "segredo123"})
        request.user = AnonymousUser()
        with self.assertLogs("portal.http", level="INFO") as cm:
            self._run(request)
        self.assertNotIn("segredo123", cm.output[0])
        self.assertNotIn("password", cm.output[0])

Cliente = get_user_model()

class TicketModelTests(TestCase):
    """
    Testes focados na lógica de negócio das Entidades (Models).
    """
    def setUp(self):
        self.user = Cliente.objects.create(email="cliente@teste.com", username="cliente_teste")
        self.ticket = Ticket.objects.create(
            cliente=self.user,
            sumario="Erro de Acesso",
            descricao="Não consigo logar no sistema",
            status_maximo="NEW",
            prioridade="3"
        )

    def test_ticket_is_closed_property(self):
        """Garante que a propriedade is_closed reconheça os status terminais."""
        # Status inicial é NEW, não deve estar fechado
        self.assertFalse(self.ticket.is_closed)

        # Muda para status terminal e verifica novamente
        self.ticket.status_maximo = "CLOSED"
        self.ticket.save()
        self.assertTrue(self.ticket.is_closed)

        self.ticket.status_maximo = "RESOLVED"
        self.ticket.save()
        self.assertTrue(self.ticket.is_closed)


class MaximoServiceTests(TestCase):
    """
    Testes da camada de Serviço que integra com a API do IBM Maximo.
    Usamos @patch para interceptar o 'requests.post' e não depender da internet.
    """
    def setUp(self):
        self.user = Cliente.objects.create(email="autor@teste.com", username="autor_teste")
        self.ticket = Ticket.objects.create(
            cliente=self.user,
            sumario="Problema ERP",
            descricao="Trava ao salvar",
            maximo_id="SR102030" # Obrigatório para o envio do Worklog funcionar
        )
        self.interacao = TicketInteracao.objects.create(
            ticket=self.ticket,
            autor=self.user,
            mensagem="Teste de envio para o Maximo"
        )

    @patch('tickets.services.requests.post')
    def test_enviar_interacao_sucesso(self, mock_post):
        """Testa o cenário onde o Maximo responde com Sucesso (200)."""
        # Configuramos o "Mock" (Dublê) para fingir que a API retornou Status 200
        mock_post.return_value.status_code = 200
        
        sucesso = MaximoSenderService.enviar_interacao(self.ticket, self.interacao)
        
        self.assertTrue(sucesso)
        mock_post.assert_called_once() # Garante que o requests.post foi chamado

    @patch('tickets.services.requests.post')
    def test_enviar_interacao_falha_api(self, mock_post):
        """Testa o comportamento do sistema quando a API do Maximo cai (500)."""
        # Simulamos uma queda no servidor do Maximo
        mock_post.return_value.status_code = 500
        mock_post.return_value.text = "Internal Server Error"
        
        sucesso = MaximoSenderService.enviar_interacao(self.ticket, self.interacao)
        
        # A função deve tratar graciosamente o erro e retornar False
        self.assertFalse(sucesso)

    def test_enviar_interacao_sem_maximo_id(self):
        """Testa a rejeição imediata se o Ticket local ainda não tiver vínculo com Maximo."""
        self.ticket.maximo_id = None
        self.ticket.save()

        sucesso = MaximoSenderService.enviar_interacao(self.ticket, self.interacao)
        self.assertFalse(sucesso)


class SecurityViewsTests(TestCase):
    """
    Testes para garantir as regras de ACL (Access Control List).
    """
    def setUp(self):
        self.client = Client()
        
        # Cria o Dono do Ticket
        self.dono = Cliente.objects.create_user(email="dono@teste.com", username="dono", password="123")
        self.dono.precisa_trocar_senha = False
        self.dono.save()

        # Cria um usuário "Invasor" (Outro cliente do portal)
        self.invasor = Cliente.objects.create_user(email="invasor@teste.com", username="invasor", password="123")
        self.invasor.precisa_trocar_senha = False
        self.invasor.save()

        self.ticket = Ticket.objects.create(cliente=self.dono, sumario="Privado", descricao="Dados sensíveis")

    def test_acesso_negado_ticket_de_terceiro(self):
        """Garante que um cliente não consiga ver a URL de detalhes do ticket de outro."""
        self.client.force_login(self.invasor)
        response = self.client.get(reverse('tickets:detalhe_ticket', kwargs={'pk': self.ticket.pk}))

        # Deve ser redirecionado para a lista de tickets (Código 302 Found) e não acessar o chamado
        self.assertRedirects(response, reverse('tickets:meus_tickets'))


class VisaoEquipeLocationTests(TestCase):
    """Visão compartilhada de chamados por Cliente.location."""

    def setUp(self):
        self.client = Client()
        # Empresa Pampa: dois usuários
        self.ana = Cliente.objects.create_user(
            email="ana@pampa.com", username="ana", password="123", location="PAMPA"
        )
        self.bruno = Cliente.objects.create_user(
            email="bruno@pampa.com", username="bruno", password="123", location="pampa"
        )
        # Empresa diferente
        self.carla = Cliente.objects.create_user(
            email="carla@abl.com", username="carla", password="123", location="ABL"
        )
        # Sem empresa (location null)
        self.diego = Cliente.objects.create_user(
            email="diego@x.com", username="diego", password="123"
        )
        for u in (self.ana, self.bruno, self.carla, self.diego):
            u.precisa_trocar_senha = False
            u.save()

        self.t_ana = Ticket.objects.create(cliente=self.ana, sumario="A", descricao="d")
        self.t_bruno = Ticket.objects.create(cliente=self.bruno, sumario="B", descricao="d")
        self.t_carla = Ticket.objects.create(cliente=self.carla, sumario="C", descricao="d")
        self.t_diego = Ticket.objects.create(cliente=self.diego, sumario="D", descricao="d")

    def test_ve_tickets_da_mesma_location_case_insensitive(self):
        visiveis = _tickets_visiveis_cliente(self.ana)
        self.assertIn(self.t_ana, visiveis)
        self.assertIn(self.t_bruno, visiveis)  # colega "pampa" minúsculo
        self.assertNotIn(self.t_carla, visiveis)

    def test_sem_location_ve_apenas_proprios(self):
        visiveis = _tickets_visiveis_cliente(self.diego)
        self.assertIn(self.t_diego, visiveis)
        self.assertNotIn(self.t_ana, visiveis)
        self.assertEqual(visiveis.count(), 1)

    def test_locations_distintas_nao_se_enxergam(self):
        self.assertNotIn(self.t_ana, _tickets_visiveis_cliente(self.carla))

    def test_permissao_concede_mesma_location(self):
        self.assertTrue(_usuario_tem_acesso_ticket(self.bruno, self.t_ana))

    def test_permissao_nega_location_diferente(self):
        self.assertFalse(_usuario_tem_acesso_ticket(self.carla, self.t_ana))

    def test_permissao_nega_terceiro_sem_location(self):
        # diego (sem location) não acessa ticket de terceiro
        self.assertFalse(_usuario_tem_acesso_ticket(self.diego, self.t_ana))
        # e ninguém acessa o ticket de diego via location vazia
        self.assertFalse(_usuario_tem_acesso_ticket(self.ana, self.t_diego))

    def test_colega_abre_e_posta_no_detalhe(self):
        self.t_ana.maximo_id = "SR999"
        self.t_ana.save()
        self.client.force_login(self.bruno)
        url = reverse("tickets:detalhe_ticket", kwargs={"pk": self.t_ana.pk})
        # GET abre (200)
        self.assertEqual(self.client.get(url).status_code, 200)
        # POST cria interação
        with patch("tickets.views.MaximoSenderService.enviar_interacao", return_value=True), \
             patch("tickets.views.NotificationService.notificar_nova_interacao"):
            self.client.post(url, {"mensagem": "ajuda do colega"})
        self.assertTrue(
            TicketInteracao.objects.filter(ticket=self.t_ana, autor=self.bruno).exists()
        )

    def test_meus_tickets_mostra_equipe(self):
        self.client.force_login(self.ana)
        resp = self.client.get(reverse("tickets:meus_tickets"))
        ids = {t.pk for t in resp.context["tickets"]}
        self.assertIn(self.t_ana.pk, ids)
        self.assertIn(self.t_bruno.pk, ids)
        self.assertNotIn(self.t_carla.pk, ids)

    def test_meus_tickets_escopo_meus(self):
        self.client.force_login(self.ana)
        resp = self.client.get(reverse("tickets:meus_tickets"), {"escopo": "meus"})
        ids = {t.pk for t in resp.context["tickets"]}
        self.assertEqual(ids, {self.t_ana.pk})

    def test_meus_tickets_escopo_equipe(self):
        self.client.force_login(self.ana)
        resp = self.client.get(reverse("tickets:meus_tickets"), {"escopo": "equipe"})
        ids = {t.pk for t in resp.context["tickets"]}
        self.assertEqual(ids, {self.t_bruno.pk})

    def test_meus_tickets_contadores(self):
        self.client.force_login(self.ana)
        resp = self.client.get(reverse("tickets:meus_tickets"))
        self.assertEqual(resp.context["count_todos"], 2)
        self.assertEqual(resp.context["count_meus"], 1)
        self.assertEqual(resp.context["count_equipe"], 1)

    def test_pagina_inicial_conta_equipe(self):
        self.client.force_login(self.ana)
        resp = self.client.get(reverse("tickets:pagina_inicial"))
        # ana + bruno = 2 abertos (status NEW por padrão), carla não conta
        self.assertEqual(resp.context["total_geral"], 2)
        self.assertEqual(resp.context["total_abertos"], 2)


class SeparacaoGmailTests(TestCase):
    """Contas @gmail são separadas dos clientes corporativos na visão de equipe.

    Dentro da mesma location coexistem 2 mundos: corporativo (domínio próprio)
    e genérico (@gmail). Cada um só enxerga o seu próprio grupo.
    """

    def setUp(self):
        self.corp1 = Cliente.objects.create_user(
            email="ana@pampa.com", username="corp1", password="123", location="PAMPA"
        )
        self.corp2 = Cliente.objects.create_user(
            email="bruno@pampa.com", username="corp2", password="123", location="PAMPA"
        )
        self.gm1 = Cliente.objects.create_user(
            email="pampa@gmail.com", username="gm1", password="123", location="PAMPA"
        )
        self.gm2 = Cliente.objects.create_user(
            email="teste@gmail.com", username="gm2", password="123", location="PAMPA"
        )
        for u in (self.corp1, self.corp2, self.gm1, self.gm2):
            u.precisa_trocar_senha = False
            u.save()
        self.t_corp1 = Ticket.objects.create(cliente=self.corp1, sumario="c1", descricao="d")
        self.t_corp2 = Ticket.objects.create(cliente=self.corp2, sumario="c2", descricao="d")
        self.t_gm1 = Ticket.objects.create(cliente=self.gm1, sumario="g1", descricao="d")
        self.t_gm2 = Ticket.objects.create(cliente=self.gm2, sumario="g2", descricao="d")

    def test_corporativo_nao_ve_gmail(self):
        vis = _tickets_visiveis_cliente(self.corp1)
        self.assertIn(self.t_corp1, vis)
        self.assertIn(self.t_corp2, vis)
        self.assertNotIn(self.t_gm1, vis)
        self.assertNotIn(self.t_gm2, vis)

    def test_gmail_ve_so_gmail_mesma_location(self):
        vis = _tickets_visiveis_cliente(self.gm1)
        self.assertIn(self.t_gm1, vis)
        self.assertIn(self.t_gm2, vis)
        self.assertNotIn(self.t_corp1, vis)
        self.assertNotIn(self.t_corp2, vis)

    def test_permissao_cruzada_gmail_corp_negada(self):
        self.assertFalse(_usuario_tem_acesso_ticket(self.corp1, self.t_gm1))
        self.assertFalse(_usuario_tem_acesso_ticket(self.gm1, self.t_corp1))

    def test_permissao_gmail_entre_gmail_concede(self):
        self.assertTrue(_usuario_tem_acesso_ticket(self.gm1, self.t_gm2))

    def test_permissao_corp_entre_corp_concede(self):
        self.assertTrue(_usuario_tem_acesso_ticket(self.corp1, self.t_corp2))


class FiltroMultiStatusTests(TestCase):
    """Filtro de status com múltipla seleção em meus_tickets e fila_atendimento."""

    def setUp(self):
        self.client = Client()
        self.user = Cliente.objects.create_user(
            email="u@acme.com", username="u", password="123", location="ACME"
        )
        self.user.precisa_trocar_senha = False
        self.user.save()
        self.t_new = Ticket.objects.create(
            cliente=self.user, sumario="n", descricao="d", status_maximo="NEW"
        )
        self.t_prog = Ticket.objects.create(
            cliente=self.user, sumario="p", descricao="d", status_maximo="INPROG"
        )
        self.t_closed = Ticket.objects.create(
            cliente=self.user, sumario="c", descricao="d", status_maximo="CLOSED"
        )

    def test_meus_tickets_multi_status(self):
        self.client.force_login(self.user)
        resp = self.client.get(
            reverse("tickets:meus_tickets"), {"status": ["NEW", "INPROG"]}
        )
        ids = {t.pk for t in resp.context["tickets"]}
        self.assertEqual(ids, {self.t_new.pk, self.t_prog.pk})
        self.assertEqual(resp.context["status_selecionados"], ["NEW", "INPROG"])

    def test_meus_tickets_status_unico_ainda_funciona(self):
        self.client.force_login(self.user)
        resp = self.client.get(reverse("tickets:meus_tickets"), {"status": "CLOSED"})
        ids = {t.pk for t in resp.context["tickets"]}
        self.assertEqual(ids, {self.t_closed.pk})

    def test_fila_multi_status(self):
        staff = Cliente.objects.create_user(
            email="s@acme.com", username="s", password="123", is_staff=True
        )
        staff.precisa_trocar_senha = False
        staff.save()
        # fila exclui tickets sem maximo_id
        for t in (self.t_new, self.t_prog, self.t_closed):
            t.maximo_id = f"SR{t.pk}"
            t.save()
        self.client.force_login(staff)
        resp = self.client.get(
            reverse("tickets:fila_atendimento"), {"status": ["NEW", "CLOSED"]}
        )
        ids = {t.pk for t in resp.context["tickets"]}
        self.assertEqual(ids, {self.t_new.pk, self.t_closed.pk})


class MarcarTodasNotificacoesLidasTests(TestCase):
    """Botão 'marcar todas como lidas' no sino de notificações."""

    def setUp(self):
        self.client = Client()
        self.user = Cliente.objects.create_user(
            email="dono@acme.com", username="dono", password="123"
        )
        self.user.precisa_trocar_senha = False
        self.user.save()
        self.outro = Cliente.objects.create_user(
            email="outro@acme.com", username="outro", password="123"
        )
        # 3 não-lidas do user + 1 já lida
        for i in range(3):
            Notificacao.objects.create(
                destinatario=self.user, mensagem=f"msg {i}", lida=False
            )
        Notificacao.objects.create(
            destinatario=self.user, mensagem="ja lida", lida=True
        )
        # notificação não-lida de outro usuário (não deve ser tocada)
        self.notif_outro = Notificacao.objects.create(
            destinatario=self.outro, mensagem="do outro", lida=False
        )

    def test_marca_todas_nao_lidas_do_usuario(self):
        self.client.force_login(self.user)
        resp = self.client.post(reverse("tickets:marcar_todas_notificacoes_lidas"))
        self.assertEqual(resp.status_code, 302)
        nao_lidas = Notificacao.objects.filter(
            destinatario=self.user, lida=False
        ).count()
        self.assertEqual(nao_lidas, 0)

    def test_nao_toca_notificacoes_de_outro_usuario(self):
        self.client.force_login(self.user)
        self.client.post(reverse("tickets:marcar_todas_notificacoes_lidas"))
        self.notif_outro.refresh_from_db()
        self.assertFalse(self.notif_outro.lida)

    def test_get_nao_permitido(self):
        self.client.force_login(self.user)
        resp = self.client.get(reverse("tickets:marcar_todas_notificacoes_lidas"))
        self.assertEqual(resp.status_code, 405)


class AreaMultiplosClientesTests(TestCase):
    """Area aceita múltiplos clientes (M2M) e o TicketForm filtra por vínculo."""

    def setUp(self):
        # PAMPA está na lista hardcoded empresas_com_area do TicketForm
        self.ana = Cliente.objects.create_user(
            email="ana@pampa.com", username="ana", password="123", location="PAMPA"
        )
        self.bruno = Cliente.objects.create_user(
            email="bruno@pampa.com", username="bruno", password="123", location="PAMPA"
        )
        self.carla = Cliente.objects.create_user(
            email="carla@pampa.com", username="carla", password="123", location="PAMPA"
        )
        self.area = Area.objects.create(nome_area="Financeiro")
        self.area.clientes.add(self.ana, self.bruno)

    def test_dois_clientes_vinculados_veem_mesma_area(self):
        form_ana = TicketForm(user=self.ana)
        form_bruno = TicketForm(user=self.bruno)
        self.assertIn(self.area, form_ana.fields["area"].queryset)
        self.assertIn(self.area, form_bruno.fields["area"].queryset)

    def test_cliente_nao_vinculado_nao_ve_area(self):
        form_carla = TicketForm(user=self.carla)
        self.assertNotIn(self.area, form_carla.fields["area"].queryset)

    def test_related_name_areas_preservado(self):
        self.assertIn(self.area, self.ana.areas.all())


from io import StringIO
from datetime import timedelta
from django.utils import timezone
from django.core.management import call_command
from django.core.management.base import OutputWrapper
from tickets.management.commands.sincronizar_maximo import Command


class ParseMaximoDateTests(SimpleTestCase):
    def setUp(self):
        self.cmd = Command()

    def test_parseia_iso_com_offset(self):
        dt = self.cmd._parse_maximo_date("2026-06-18T14:30:00-03:00")
        self.assertIsNotNone(dt)
        self.assertTrue(timezone.is_aware(dt))

    def test_torna_aware_data_naive(self):
        dt = self.cmd._parse_maximo_date("2026-06-18T14:30:00")
        self.assertIsNotNone(dt)
        self.assertTrue(timezone.is_aware(dt))

    def test_retorna_none_para_vazio(self):
        self.assertIsNone(self.cmd._parse_maximo_date(""))
        self.assertIsNone(self.cmd._parse_maximo_date(None))

    def test_retorna_none_para_invalido(self):
        self.assertIsNone(self.cmd._parse_maximo_date("xx/yy/zz"))


class SyncMaximoMatchTests(TestCase):
    """Guarda de data no match por texto do sync Maximo."""

    def _cmd(self):
        cmd = Command()
        cmd.stdout = OutputWrapper(StringIO())  # silencia saída no teste
        return cmd

    def _novo_ticket(self, sumario="Sistema Inoperante"):
        user = Cliente.objects.create(email="u@sync.com", username="u_sync")
        return Ticket.objects.create(
            cliente=user, sumario=sumario, descricao="d", status_maximo="NEW"
        )

    def _item(self, ticket, *, ticketid, status, delta):
        """Monta um item da API com reportdate = data_criacao + delta."""
        return {
            "ticketid": ticketid,
            "description": ticket.sumario,
            "status": status,
            "owner": "tecnico",
            "reportdate": (ticket.data_criacao + delta).isoformat(),
        }

    def test_nao_vincula_sr_fechado_antigo(self):
        # Bug original: SR CLOSED antigo no histórico com mesmo nome.
        # Barrado pela guarda de DATA (reportdate < criação), não pelo status.
        ticket = self._novo_ticket()
        item = self._item(ticket, ticketid="SR-OLD", status="CLOSED",
                          delta=timedelta(days=-30))
        self._cmd().processar_tickets([item])
        ticket.refresh_from_db()
        self.assertIsNone(ticket.maximo_id)
        self.assertEqual(ticket.status_maximo, "NEW")

    def test_vincula_sr_fechado_recente(self):
        # SR CLOSED com reportdate recente (ticket aberto+fechado rápido) DEVE
        # vincular e fechar no portal, mesmo sem vínculo prévio.
        ticket = self._novo_ticket()
        item = self._item(ticket, ticketid="SR-FAST", status="CLOSED",
                          delta=timedelta(minutes=1))
        self._cmd().processar_tickets([item])
        ticket.refresh_from_db()
        self.assertEqual(ticket.maximo_id, "SR-FAST")
        self.assertEqual(ticket.status_maximo, "CLOSED")

    def test_nao_vincula_sr_ativo_anterior_a_criacao(self):
        # Isola a guarda de DATA (status não-terminal, mas reportdate antiga)
        ticket = self._novo_ticket()
        item = self._item(ticket, ticketid="SR-OLD2", status="INPROG",
                          delta=timedelta(hours=-2))
        self._cmd().processar_tickets([item])
        ticket.refresh_from_db()
        self.assertIsNone(ticket.maximo_id)
        self.assertEqual(ticket.status_maximo, "NEW")

    def test_nao_vincula_sem_reportdate(self):
        ticket = self._novo_ticket()
        item = {"ticketid": "SR-X", "description": ticket.sumario,
                "status": "INPROG", "owner": "t", "reportdate": ""}
        self._cmd().processar_tickets([item])
        ticket.refresh_from_db()
        self.assertIsNone(ticket.maximo_id)

    def test_vincula_sr_recente(self):
        ticket = self._novo_ticket()
        item = self._item(ticket, ticketid="SR-NEW", status="INPROG",
                          delta=timedelta(minutes=1))
        self._cmd().processar_tickets([item])
        ticket.refresh_from_db()
        self.assertEqual(ticket.maximo_id, "SR-NEW")
        self.assertEqual(ticket.status_maximo, "INPROG")

    def test_vincula_dentro_do_buffer(self):
        # reportdate 2 min ANTES da criação ainda casa (buffer de 5 min)
        ticket = self._novo_ticket()
        item = self._item(ticket, ticketid="SR-BUF", status="INPROG",
                          delta=timedelta(minutes=-2))
        self._cmd().processar_tickets([item])
        ticket.refresh_from_db()
        self.assertEqual(ticket.maximo_id, "SR-BUF")

    def test_item_com_description_nula_nao_quebra_sync(self):
        # _dropnulls=0 faz o Maximo devolver "description": null para SR sem
        # descrição; item.get('description', '') retorna None, não o default.
        ticket = self._novo_ticket()
        item = {"ticketid": "SR-NULL", "description": None, "status": "INPROG",
                "owner": "t", "reportdate": timezone.now().isoformat()}
        self._cmd().processar_tickets([item])
        ticket.refresh_from_db()
        self.assertIsNone(ticket.maximo_id)

    def test_item_com_description_nula_nao_impede_demais(self):
        # O item quebrado não pode abortar o lote inteiro.
        ticket = self._novo_ticket()
        item_ruim = {"ticketid": "SR-NULL", "description": None,
                     "status": "INPROG", "owner": "t",
                     "reportdate": timezone.now().isoformat()}
        item_bom = self._item(ticket, ticketid="SR-OK", status="INPROG",
                              delta=timedelta(minutes=1))
        self._cmd().processar_tickets([item_ruim, item_bom])
        ticket.refresh_from_db()
        self.assertEqual(ticket.maximo_id, "SR-OK")

    def test_ticket_ja_vinculado_fecha_normal(self):
        # Guarda NÃO afeta tickets já vinculados: fechamento legítimo passa
        ticket = self._novo_ticket()
        ticket.maximo_id = "SR-LIGADO"
        ticket.save()
        item = {"ticketid": "SR-LIGADO", "description": ticket.sumario,
                "status": "CLOSED", "owner": "t",
                "reportdate": (ticket.data_criacao - timedelta(days=10)).isoformat()}
        self._cmd().processar_tickets([item])
        ticket.refresh_from_db()
        self.assertEqual(ticket.status_maximo, "CLOSED")


from tickets.management.commands.auditar_vinculos_maximo import Command as AuditCommand


class AuditarVinculosTests(TestCase):
    """Auditoria read-only de vínculos legados errados (SR anterior à criação)."""

    def _cmd(self):
        cmd = AuditCommand()
        cmd._buf = StringIO()
        cmd.stdout = OutputWrapper(cmd._buf)
        return cmd

    def _ticket(self, maximo_id, status="CLOSED", sumario="Sistema Inoperante"):
        user = Cliente.objects.create(email=f"{maximo_id}@a.com", username=f"u{maximo_id}")
        return Ticket.objects.create(
            cliente=user, sumario=sumario, descricao="d",
            status_maximo=status, maximo_id=maximo_id,
        )

    def _item(self, ticket, *, ticketid, status, delta, sumario=None):
        return {
            "ticketid": ticketid,
            "description": sumario if sumario is not None else ticket.sumario,
            "status": status,
            "reportdate": (ticket.data_criacao + delta).isoformat(),
        }

    def test_sinaliza_vinculo_legado_e_sugere_sr_correto(self):
        # Ticket colado num SR antigo CLOSED; existe SR recente de mesmo nome.
        ticket = self._ticket(maximo_id="2177", status="CLOSED")
        itens = [
            self._item(ticket, ticketid="2177", status="CLOSED", delta=timedelta(days=-30)),
            self._item(ticket, ticketid="2260", status="DOC", delta=timedelta(minutes=1)),
        ]
        cmd = self._cmd()
        cmd.auditar(itens)
        out = cmd._buf.getvalue()
        self.assertIn("[SUSPEITO]", out)
        self.assertIn(f"Ticket #{ticket.id}", out)
        self.assertIn("2260", out)                       # sugere o SR correto
        self.assertIn("Vínculos SUSPEITOS (legado): 1", out)

    def test_nao_sinaliza_vinculo_coerente(self):
        # Ticket vinculado a SR cujo reportdate é posterior à criação: OK.
        ticket = self._ticket(maximo_id="2260", status="DOC")
        itens = [
            self._item(ticket, ticketid="2260", status="DOC", delta=timedelta(minutes=1)),
        ]
        cmd = self._cmd()
        cmd.auditar(itens)
        out = cmd._buf.getvalue()
        self.assertNotIn("[SUSPEITO]", out)
        self.assertIn("Nenhum vínculo suspeito encontrado.", out)


import json as _json
from unittest.mock import MagicMock
from django.core.files.uploadedfile import SimpleUploadedFile


class CriarSRTests(TestCase):
    """Criação da SR no Maximo via REST (substitui e-mail Listener)."""

    def setUp(self):
        self.user = Cliente.objects.create(
            email="sr@teste.com", username="sr_user",
            location="PAMPA", person_id="PESSOA01",
        )
        self.ambiente = Ambiente.objects.create(
            nome_ambiente="ERP", numero_ativo="008"
        )
        self.ambiente.clientes.add(self.user)
        self.area = Area.objects.create(nome_area="Financeiro")
        self.ticket = Ticket.objects.create(
            cliente=self.user, sumario="Erro no ERP",
            descricao="Trava ao salvar", prioridade="2",
            ambiente=self.ambiente, area=self.area,
        )

    def _resp(self, status, body):
        m = MagicMock()
        m.status_code = status
        m.json.return_value = body
        m.text = _json.dumps(body)
        return m

    @patch("tickets.services.requests.post")
    def test_sucesso_retorna_record_com_ticketid(self, mock_post):
        mock_post.return_value = self._resp(201, {
            "ticketid": "2277",
            "href": "https://mx/os/ITC_PORTAL_API/_ABC--",
            "doclinks": {"href": "https://mx/os/ITC_PORTAL_API/_ABC--/doclinks"},
        })
        sr = MaximoSenderService.criar_sr(self.ticket, self.user)
        self.assertIsNotNone(sr)
        self.assertEqual(sr["ticketid"], "2277")

    @patch("tickets.services.requests.post")
    def test_monta_payload_completo(self, mock_post):
        mock_post.return_value = self._resp(201, {"ticketid": "1"})
        MaximoSenderService.criar_sr(self.ticket, self.user)
        enviado = _json.loads(mock_post.call_args.kwargs["data"])
        self.assertEqual(enviado["class"], "SR")
        self.assertEqual(enviado["siteid"], "ITCBR")
        self.assertEqual(enviado["description"], "Erro no ERP")
        self.assertEqual(enviado["description_longdescription"], "Trava ao salvar")
        self.assertEqual(enviado["reportedpriority"], 2)  # inteiro, não "2"
        self.assertEqual(enviado["assetnum"], "008")
        self.assertEqual(enviado["itc_area"], "Financeiro")
        self.assertEqual(enviado["location"], "PAMPA")
        self.assertEqual(enviado["affectedpersonid"], "PESSOA01")
        self.assertEqual(enviado["reportedby"], "PESSOA01")

    @patch("tickets.services.requests.post")
    def test_omite_campos_opcionais_vazios(self, mock_post):
        mock_post.return_value = self._resp(201, {"ticketid": "1"})
        user2 = Cliente.objects.create(email="x@x.com", username="x")  # sem location/person_id
        ticket2 = Ticket.objects.create(
            cliente=user2, sumario="s", descricao="d", prioridade="3",
        )  # sem ambiente/area
        MaximoSenderService.criar_sr(ticket2, user2)
        enviado = _json.loads(mock_post.call_args.kwargs["data"])
        for chave in ("assetnum", "itc_area", "location", "affectedpersonid", "reportedby"):
            self.assertNotIn(chave, enviado)

    @patch("tickets.services.requests.post")
    def test_prioridade_invalida_e_omitida(self, mock_post):
        mock_post.return_value = self._resp(201, {"ticketid": "1"})
        self.ticket.prioridade = ""
        self.ticket.save()
        sr = MaximoSenderService.criar_sr(self.ticket, self.user)
        enviado = _json.loads(mock_post.call_args.kwargs["data"])
        self.assertNotIn("reportedpriority", enviado)
        self.assertIsNotNone(sr)

    @patch("tickets.services.requests.post")
    def test_falha_http_retorna_none(self, mock_post):
        mock_post.return_value = self._resp(500, {"Error": "down"})
        self.assertIsNone(MaximoSenderService.criar_sr(self.ticket, self.user))

    @patch("tickets.services.requests.post")
    def test_resposta_sem_ticketid_retorna_none(self, mock_post):
        mock_post.return_value = self._resp(201, {"description": "criou mas sem id"})
        self.assertIsNone(MaximoSenderService.criar_sr(self.ticket, self.user))

    @patch("tickets.services.requests.post", side_effect=Exception("timeout"))
    def test_excecao_retorna_none(self, mock_post):
        self.assertIsNone(MaximoSenderService.criar_sr(self.ticket, self.user))


class DoclinkUploadTests(TestCase):
    """Upload de anexos para os DOCLINKS de uma SR (fluxo de criação REST)."""

    def _arquivo(self, nome="evidencia.png"):
        return SimpleUploadedFile(nome, b"\x89PNG\r\n\x1a\nconteudo", content_type="image/png")

    @patch("tickets.services.requests.post")
    def test_post_doclink_sucesso(self, mock_post):
        mock_post.return_value.status_code = 201
        ok = MaximoSenderService._post_doclink(
            "https://mx/_ABC--/doclinks", self._arquivo(), "KEY"
        )
        self.assertTrue(ok)
        headers = mock_post.call_args.kwargs["headers"]
        self.assertEqual(headers["slug"], "evidencia.png")
        self.assertEqual(headers["apikey"], "KEY")
        self.assertEqual(headers["Content-Type"], "image/png")

    @patch("tickets.services.requests.post")
    def test_post_doclink_falha(self, mock_post):
        mock_post.return_value.status_code = 500
        mock_post.return_value.text = "erro"
        ok = MaximoSenderService._post_doclink(
            "https://mx/_ABC--/doclinks", self._arquivo(), "KEY"
        )
        self.assertFalse(ok)

    @patch("tickets.services.requests.post")
    def test_enviar_anexos_criacao_envia_todos(self, mock_post):
        mock_post.return_value.status_code = 201
        ok = MaximoSenderService.enviar_anexos_criacao(
            "https://mx/_ABC--/doclinks",
            [self._arquivo("a.png"), self._arquivo("b.png")],
        )
        self.assertTrue(ok)
        self.assertEqual(mock_post.call_count, 2)
        self.assertEqual(mock_post.call_args.kwargs["data"] is not None, True)

    @patch("tickets.services.requests.post")
    def test_enviar_anexos_criacao_lista_vazia_nao_chama_api(self, mock_post):
        ok = MaximoSenderService.enviar_anexos_criacao("https://mx/_ABC--/doclinks", [])
        self.assertTrue(ok)
        mock_post.assert_not_called()

    @patch("tickets.services.requests.post")
    def test_enviar_anexos_criacao_uma_falha_retorna_false(self, mock_post):
        r_ok = MagicMock(); r_ok.status_code = 201
        r_bad = MagicMock(); r_bad.status_code = 500; r_bad.text = "x"
        mock_post.side_effect = [r_ok, r_bad]
        ok = MaximoSenderService.enviar_anexos_criacao(
            "https://mx/_ABC--/doclinks",
            [self._arquivo("a.png"), self._arquivo("b.png")],
        )
        self.assertFalse(ok)


class CriarTicketViewRESTTests(TestCase):
    """View criar_ticket usa REST (criar_sr) e cai no e-mail só em falha."""

    def setUp(self):
        self.client = Client()
        self.user = Cliente.objects.create_user(
            email="abre@acme.com", username="abre", password="123",
            location="ACME", person_id="P01",
        )
        self.user.precisa_trocar_senha = False
        self.user.save()
        self.ambiente = Ambiente.objects.create(nome_ambiente="ERP", numero_ativo="008")
        self.ambiente.clientes.add(self.user)
        self.client.force_login(self.user)

    def _docx(self, nome="req.docx"):
        # Header PK -> categoria zip (docx). MIME .docx está na allowlist do form.
        return SimpleUploadedFile(
            nome, b"PK\x03\x04docxbytes",
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )

    def _post_valido(self):
        data = {
            "sumario": "Erro no ERP",
            "descricao": "Trava ao salvar",
            "prioridade": "2",
            "ambiente": self.ambiente.id,
            "documento_requisicao": self._docx(),
        }
        return self.client.post(reverse("tickets:criar_ticket"), data)

    @patch("tickets.views.MaximoEmailService.enviar_ticket_maximo")
    @patch("tickets.views.MaximoSenderService.enviar_anexos_criacao")
    @patch("tickets.views.MaximoSenderService.criar_sr")
    def test_sucesso_rest_grava_maximo_id_sem_email(self, mock_criar, mock_anexos, mock_email):
        mock_criar.return_value = {
            "ticketid": "2277",
            "href": "https://mx/_ABC--",
            "doclinks": {"href": "https://mx/_ABC--/doclinks"},
        }
        resp = self._post_valido()
        self.assertRedirects(resp, reverse("tickets:ticket_sucesso"))
        ticket = Ticket.objects.get(sumario="Erro no ERP")
        self.assertEqual(ticket.maximo_id, "2277")
        mock_criar.assert_called_once()
        mock_email.assert_not_called()

    @patch("tickets.views.MaximoEmailService.enviar_ticket_maximo")
    @patch("tickets.views.MaximoSenderService.criar_sr", return_value=None)
    def test_falha_rest_cai_no_email(self, mock_criar, mock_email):
        resp = self._post_valido()
        self.assertRedirects(resp, reverse("tickets:ticket_sucesso"))
        ticket = Ticket.objects.get(sumario="Erro no ERP")
        self.assertIsNone(ticket.maximo_id)
        mock_email.assert_called_once()


class CriarTicketLoggingTests(TestCase):
    """Todo evento de criação de ticket deve ser registrado no log
    (sucesso REST, sucesso fallback e-mail, falha REST, erro, form inválido)."""

    def setUp(self):
        self.client = Client()
        self.user = Cliente.objects.create_user(
            email="log@acme.com", username="logger_user", password="123",
            location="ACME", person_id="P01",
        )
        self.user.precisa_trocar_senha = False
        self.user.save()
        self.ambiente = Ambiente.objects.create(nome_ambiente="ERP", numero_ativo="008")
        self.ambiente.clientes.add(self.user)
        self.client.force_login(self.user)

    def _docx(self, nome="req.docx"):
        return SimpleUploadedFile(
            nome, b"PK\x03\x04docxbytes",
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )

    def _post_valido(self):
        data = {
            "sumario": "Erro no ERP",
            "descricao": "Trava ao salvar",
            "prioridade": "2",
            "ambiente": self.ambiente.id,
            "documento_requisicao": self._docx(),
        }
        return self.client.post(reverse("tickets:criar_ticket"), data)

    @patch("tickets.views.MaximoEmailService.enviar_ticket_maximo")
    @patch("tickets.views.MaximoSenderService.enviar_anexos_criacao")
    @patch("tickets.views.MaximoSenderService.criar_sr")
    def test_loga_sucesso_rest(self, mock_criar, mock_anexos, mock_email):
        mock_criar.return_value = {
            "ticketid": "2277",
            "href": "https://mx/_ABC--",
            "doclinks": {"href": "https://mx/_ABC--/doclinks"},
        }
        with self.assertLogs("tickets.views", level="INFO") as cm:
            self._post_valido()
        linhas = "\n".join(cm.output)
        self.assertIn("2277", linhas)
        self.assertRegex(linhas, r"INFO.*[Ss]ucesso|INFO.*criada.*REST|INFO.*via REST")

    @patch("tickets.views.MaximoEmailService.enviar_ticket_maximo")
    @patch("tickets.views.MaximoSenderService.criar_sr", return_value=None)
    def test_loga_falha_rest_e_sucesso_fallback(self, mock_criar, mock_email):
        with self.assertLogs("tickets.views", level="INFO") as cm:
            self._post_valido()
        linhas = "\n".join(cm.output)
        # Falha do REST registrada (WARNING)
        self.assertRegex(linhas, r"WARNING.*(REST|criar_sr).*(falh|fallback)")
        # Sucesso do envio por e-mail registrado (INFO)
        self.assertRegex(linhas, r"INFO.*(e-mail|email|fallback|Listener)")

    @patch("tickets.views.MaximoEmailService.enviar_ticket_maximo", side_effect=Exception("smtp down"))
    @patch("tickets.views.MaximoSenderService.criar_sr", return_value=None)
    def test_loga_erro_fallback_email(self, mock_criar, mock_email):
        with self.assertLogs("tickets.views", level="ERROR") as cm:
            self._post_valido()
        self.assertRegex("\n".join(cm.output), r"ERROR.*fallback")

    def test_loga_form_invalido(self):
        # POST sem documento_requisicao (obrigatório) -> form inválido
        data = {"sumario": "x", "descricao": "y", "prioridade": "2", "ambiente": self.ambiente.id}
        with self.assertLogs("tickets.views", level="WARNING") as cm:
            self.client.post(reverse("tickets:criar_ticket"), data)
        linhas = "\n".join(cm.output)
        self.assertRegex(linhas, r"WARNING.*(inválid|invalid|REJEITAD)")
        # Não deve vazar valores dos campos, só nomes
        self.assertIn("documento_requisicao", linhas)


import tempfile
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage as _FSStorage
from tickets.storage import ToleranteS3Storage


class ToleranteStorageLoggingTests(SimpleTestCase):
    """ToleranteS3Storage usa logger (sem print/emoji) para não quebrar
    stdout cp1252 no Windows e manter rastro no log."""

    def _storage(self):
        # Instancia sem chamar __init__ (evita setup real do S3/boto3).
        st = ToleranteS3Storage.__new__(ToleranteS3Storage)
        st.local_storage = _FSStorage(location=tempfile.mkdtemp())
        return st

    @patch("tickets.storage.S3Boto3Storage.save", return_value="nuvem/arquivo.txt")
    def test_intercept_loga_sem_emoji(self, mock_super_save):
        st = self._storage()
        with self.assertLogs("tickets.storage", level="DEBUG") as cm:
            nome = st.save("arquivo.txt", ContentFile(b"dados"))
        self.assertEqual(nome, "nuvem/arquivo.txt")
        saida = "\n".join(cm.output)
        self.assertIn("arquivo.txt", saida)
        self.assertNotIn("🚀", saida)

    @patch("tickets.storage.S3Boto3Storage.save", side_effect=Exception("nuvem fora"))
    def test_fallback_loga_sem_emoji_e_salva_local(self, mock_super_save):
        st = self._storage()
        with self.assertLogs("tickets.storage", level="WARNING") as cm:
            nome = st.save("local.txt", ContentFile(b"dados"))
        saida = "\n".join(cm.output)
        # Caiu pro disco local e registrou o incidente sem emojis
        self.assertTrue(st.local_storage.exists(nome))
        self.assertNotIn("⚠️", saida)
        self.assertNotIn("🛡️", saida)
        self.assertIn("nuvem fora", saida)


class _SyncThread:
    """Thread falsa que executa o target imediatamente (síncrono) nos testes,
    para checar o efeito do upload de anexos sem corrida de thread real."""

    def __init__(self, target=None, args=(), kwargs=None):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self):
        self._target(*self._args, **self._kwargs)


class CriarTicketRobustezTests(TestCase):
    """Robustez da criação: falha do Maximo não vira erro de banco (#1) e
    o estado de sincronização de anexos é rastreado (#2)."""

    def setUp(self):
        self.client = Client()
        self.user = Cliente.objects.create_user(
            email="rob@acme.com", username="rob", password="123",
            location="ACME", person_id="P01",
        )
        self.user.precisa_trocar_senha = False
        self.user.save()
        self.ambiente = Ambiente.objects.create(nome_ambiente="ERP", numero_ativo="008")
        self.ambiente.clientes.add(self.user)
        self.client.force_login(self.user)

    def _docx(self, nome="req.docx"):
        return SimpleUploadedFile(
            nome, b"PK\x03\x04docxbytes",
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )

    def _png(self, nome="ev.png"):
        return SimpleUploadedFile(nome, b"\x89PNG\r\n\x1a\nbytes", content_type="image/png")

    def _data(self, **extra):
        data = {
            "sumario": "Erro no ERP",
            "descricao": "Trava ao salvar",
            "prioridade": "2",
            "ambiente": self.ambiente.id,
            "documento_requisicao": self._docx(),
        }
        data.update(extra)
        return data

    def _post(self, **extra):
        return self.client.post(reverse("tickets:criar_ticket"), self._data(**extra))

    # ---------- #1: falha do Maximo não vira erro de banco ----------

    @patch("tickets.views.MaximoSenderService.criar_sr", side_effect=Exception("maximo explodiu"))
    def test_falha_inesperada_maximo_nao_vira_erro_de_banco(self, mock_criar):
        # Erro inesperado na integração NÃO deve re-renderizar o form com
        # "erro ao guardar" (convite a reenvio/duplicado). Ticket fica salvo
        # e o usuário é redirecionado para sucesso.
        resp = self._post()
        self.assertRedirects(resp, reverse("tickets:ticket_sucesso"))
        self.assertTrue(Ticket.objects.filter(sumario="Erro no ERP").exists())

    @patch("tickets.views.TicketAnexo.objects.create", side_effect=Exception("db down"))
    def test_falha_persistencia_nao_cria_ticket(self, mock_create):
        # Falha DENTRO da transação (ao salvar anexo) deve dar rollback total:
        # nenhum ticket persiste, e o form é re-renderizado (status 200).
        resp = self._post(arquivo=self._png())
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Ticket.objects.filter(sumario="Erro no ERP").exists())

    # ---------- #2: rastreio de sincronização de anexos ----------

    @patch("tickets.views.threading.Thread", _SyncThread)
    @patch("tickets.views.MaximoSenderService.enviar_anexos_criacao", return_value=True)
    @patch("tickets.views.MaximoSenderService.criar_sr")
    def test_anexos_sincronizados_true_quando_upload_ok(self, mock_criar, mock_anexos):
        mock_criar.return_value = {
            "ticketid": "2277", "href": "https://mx/_A--",
            "doclinks": {"href": "https://mx/_A--/doclinks"},
        }
        self._post()
        t = Ticket.objects.get(sumario="Erro no ERP")
        self.assertTrue(t.anexos_sincronizados)

    @patch("tickets.views.threading.Thread", _SyncThread)
    @patch("tickets.views.MaximoSenderService.enviar_anexos_criacao", return_value=False)
    @patch("tickets.views.MaximoSenderService.criar_sr")
    def test_anexos_sincronizados_false_quando_upload_falha(self, mock_criar, mock_anexos):
        mock_criar.return_value = {
            "ticketid": "2277", "href": "https://mx/_A--",
            "doclinks": {"href": "https://mx/_A--/doclinks"},
        }
        self._post()
        t = Ticket.objects.get(sumario="Erro no ERP")
        self.assertFalse(t.anexos_sincronizados)

    @patch("tickets.views.MaximoSenderService.enviar_anexos_criacao")
    @patch("tickets.views.MaximoSenderService.criar_sr")
    def test_anexos_sincronizados_false_quando_sr_sem_doclinks(self, mock_criar, mock_anexos):
        # SR criada mas resposta sem doclinks/href -> anexos não podem subir.
        mock_criar.return_value = {"ticketid": "2277"}
        self._post()
        t = Ticket.objects.get(sumario="Erro no ERP")
        self.assertFalse(t.anexos_sincronizados)
        mock_anexos.assert_not_called()


class SeguidoresTests(TestCase):
    """Seguidores: consultores extras designados pela liderança ganham
    acesso de leitura+interação e recebem notificações. Só suporte/líder
    pode designá-los; só usuários do grupo Consultores podem ser seguidores."""

    def setUp(self):
        self.client = Client()
        self.g_consultores = Group.objects.create(name="Consultores")
        self.g_lider = Group.objects.create(name="lider_suporte")

        # Dono corporativo do ticket (location distinta dos consultores).
        self.dono = Cliente.objects.create_user(
            email="dono@corp.com", username="dono", password="123", location="CORP"
        )
        # Líder de suporte (designa seguidores).
        self.lider = Cliente.objects.create_user(
            email="lider@itc.com", username="lider", password="123"
        )
        self.lider.groups.add(self.g_lider)

        # Consultor owner do ticket.
        self.cons_owner = Cliente.objects.create_user(
            email="owner@cons.com", username="cowner", password="123", person_id="P_OWNER"
        )
        self.cons_owner.groups.add(self.g_consultores)

        # Consultor que será seguidor (sem acesso natural ao ticket).
        self.cons_seg = Cliente.objects.create_user(
            email="seg@cons.com", username="cseg", password="123", person_id="P_SEG"
        )
        self.cons_seg.groups.add(self.g_consultores)

        for u in (self.dono, self.lider, self.cons_owner, self.cons_seg):
            u.precisa_trocar_senha = False
            u.save()

        self.ticket = Ticket.objects.create(
            cliente=self.dono, sumario="Privado", descricao="x",
            owner="P_OWNER", maximo_id="SR-1",
        )

        cache.clear()

    # ---------- Acesso ----------

    def test_consultor_sem_vinculo_nao_acessa(self):
        self.client.force_login(self.cons_seg)
        resp = self.client.get(reverse("tickets:detalhe_ticket", kwargs={"pk": self.ticket.pk}))
        self.assertRedirects(resp, reverse("tickets:meus_tickets"))

    def test_seguidor_ganha_acesso_ao_detalhe(self):
        self.ticket.seguidores.add(self.cons_seg)
        self.client.force_login(self.cons_seg)
        resp = self.client.get(reverse("tickets:detalhe_ticket", kwargs={"pk": self.ticket.pk}))
        self.assertEqual(resp.status_code, 200)

    def test_helper_reconhece_seguidor(self):
        self.assertFalse(_usuario_tem_acesso_ticket(self.cons_seg, self.ticket))
        self.ticket.seguidores.add(self.cons_seg)
        self.assertTrue(_usuario_tem_acesso_ticket(self.cons_seg, self.ticket))

    def test_seguidor_ve_ticket_na_fila(self):
        self.ticket.seguidores.add(self.cons_seg)
        self.client.force_login(self.cons_seg)
        resp = self.client.get(reverse("tickets:fila_atendimento"))
        self.assertContains(resp, "SR-1")

    # ---------- Gerência (quem pode designar) ----------

    def test_lider_define_seguidores(self):
        self.client.force_login(self.lider)
        resp = self.client.post(
            reverse("tickets:gerenciar_seguidores", kwargs={"pk": self.ticket.pk}),
            {"seguidores": [self.cons_seg.id]},
        )
        self.assertRedirects(resp, reverse("tickets:detalhe_ticket", kwargs={"pk": self.ticket.pk}))
        self.assertIn(self.cons_seg, self.ticket.seguidores.all())

    @override_settings(RATELIMIT_ENABLE=True)
    def test_flood_seguidores_bloqueado_por_ratelimit(self):
        self.client.force_login(self.lider)
        url = reverse("tickets:gerenciar_seguidores", kwargs={"pk": self.ticket.pk})
        # 10 primeiros passam.
        for _ in range(10):
            ok = self.client.post(
                url, {"seguidores": [self.cons_seg.id]},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
            self.assertEqual(ok.status_code, 200)
        # 11º no mesmo minuto é bloqueado.
        resp = self.client.post(
            url, {"seguidores": [self.cons_seg.id]},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp.json()["status"], "error")

    def test_lider_define_seguidores_ajax(self):
        self.client.force_login(self.lider)
        resp = self.client.post(
            reverse("tickets:gerenciar_seguidores", kwargs={"pk": self.ticket.pk}),
            {"seguidores": [self.cons_seg.id]},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "success")
        self.assertIn(self.cons_seg, self.ticket.seguidores.all())

    def test_consultor_nao_pode_designar(self):
        self.client.force_login(self.cons_owner)
        self.client.post(
            reverse("tickets:gerenciar_seguidores", kwargs={"pk": self.ticket.pk}),
            {"seguidores": [self.cons_seg.id]},
        )
        self.assertNotIn(self.cons_seg, self.ticket.seguidores.all())

    def test_apenas_consultores_viram_seguidores(self):
        # dono não é do grupo Consultores -> deve ser ignorado.
        self.client.force_login(self.lider)
        self.client.post(
            reverse("tickets:gerenciar_seguidores", kwargs={"pk": self.ticket.pk}),
            {"seguidores": [self.dono.id, self.cons_seg.id]},
        )
        segs = set(self.ticket.seguidores.all())
        self.assertIn(self.cons_seg, segs)
        self.assertNotIn(self.dono, segs)

    # ---------- Notificação ----------

    @patch.object(NotificationService, "_enviar_email_generico")
    def test_seguidor_recebe_notificacao(self, mock_mail):
        self.ticket.seguidores.add(self.cons_seg)
        interacao = TicketInteracao.objects.create(
            ticket=self.ticket, autor=self.cons_owner, mensagem="atualização"
        )
        NotificationService.notificar_nova_interacao(self.ticket, interacao)
        self.assertTrue(
            Notificacao.objects.filter(destinatario=self.cons_seg, ticket=self.ticket).exists()
        )

    @patch.object(NotificationService, "_enviar_email_generico")
    def test_autor_nao_recebe_notificacao(self, mock_mail):
        self.ticket.seguidores.add(self.cons_seg)
        interacao = TicketInteracao.objects.create(
            ticket=self.ticket, autor=self.cons_seg, mensagem="eu mesmo"
        )
        NotificationService.notificar_nova_interacao(self.ticket, interacao)
        self.assertFalse(
            Notificacao.objects.filter(destinatario=self.cons_seg, ticket=self.ticket).exists()
        )


class TelaSucessoTests(TestCase):
    """Tela de sucesso rica: mostra nº SR, resumo e CTA de acompanhamento,
    com validação de acesso e fallback gracioso sem contexto."""

    def setUp(self):
        self.client = Client()
        self.user = Cliente.objects.create_user(
            email="suc@acme.com", username="suc", password="123",
            location="ACME", person_id="P01",
        )
        self.user.precisa_trocar_senha = False
        self.user.save()
        self.outro = Cliente.objects.create_user(
            email="intruso@acme.com", username="intruso", password="123",
        )
        self.outro.precisa_trocar_senha = False
        self.outro.save()
        self.ambiente = Ambiente.objects.create(nome_ambiente="ERP", numero_ativo="008")
        self.ambiente.clientes.add(self.user)
        self.ticket = Ticket.objects.create(
            cliente=self.user, sumario="Erro no ERP", descricao="Trava ao salvar",
            prioridade="2", ambiente=self.ambiente, maximo_id="2277",
        )

    def _set_session_ticket(self, ticket_id):
        session = self.client.session
        session["ticket_sucesso_id"] = ticket_id
        session.save()

    def test_mostra_numero_sr_e_resumo(self):
        self.client.force_login(self.user)
        self._set_session_ticket(self.ticket.id)
        resp = self.client.get(reverse("tickets:ticket_sucesso"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["ticket"], self.ticket)
        self.assertContains(resp, "2277")          # nº SR
        self.assertContains(resp, "Erro no ERP")   # sumário

    def test_cta_acompanhar_aponta_para_detalhe(self):
        self.client.force_login(self.user)
        self._set_session_ticket(self.ticket.id)
        resp = self.client.get(reverse("tickets:ticket_sucesso"))
        url_detalhe = reverse("tickets:detalhe_ticket", kwargs={"pk": self.ticket.pk})
        self.assertContains(resp, url_detalhe)

    def test_consome_session_uma_vez(self):
        # Após exibir, a chave é removida -> refresh não remostra o ticket.
        self.client.force_login(self.user)
        self._set_session_ticket(self.ticket.id)
        self.client.get(reverse("tickets:ticket_sucesso"))
        resp2 = self.client.get(reverse("tickets:ticket_sucesso"))
        self.assertIsNone(resp2.context["ticket"])

    def test_acesso_direto_sem_session_versao_generica(self):
        self.client.force_login(self.user)
        resp = self.client.get(reverse("tickets:ticket_sucesso"))
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.context["ticket"])

    def test_acl_nega_ticket_de_terceiro(self):
        # intruso (sem location/vínculo) não pode ver resumo do ticket alheio,
        # mesmo que o id esteja na sessão dele.
        self.client.force_login(self.outro)
        self._set_session_ticket(self.ticket.id)
        resp = self.client.get(reverse("tickets:ticket_sucesso"))
        self.assertIsNone(resp.context["ticket"])

    def test_fallback_sem_maximo_id_mostra_em_processamento(self):
        self.ticket.maximo_id = None
        self.ticket.save()
        self.client.force_login(self.user)
        self._set_session_ticket(self.ticket.id)
        resp = self.client.get(reverse("tickets:ticket_sucesso"))
        self.assertEqual(resp.context["ticket"], self.ticket)
        self.assertContains(resp, "processamento")
        # CTA acompanhar ainda presente (usa PK local)
        url_detalhe = reverse("tickets:detalhe_ticket", kwargs={"pk": self.ticket.pk})
        self.assertContains(resp, url_detalhe)

    def test_criar_ticket_grava_id_na_session(self):
        self.client.force_login(self.user)
        with patch("tickets.views.MaximoSenderService.criar_sr", return_value=None), \
             patch("tickets.views.MaximoEmailService.enviar_ticket_maximo"):
            data = {
                "sumario": "Novo problema", "descricao": "detalhe",
                "prioridade": "3", "ambiente": self.ambiente.id,
                "documento_requisicao": SimpleUploadedFile(
                    "req.docx", b"PK\x03\x04docxbytes",
                    content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                ),
            }
            self.client.post(reverse("tickets:criar_ticket"), data)
        novo = Ticket.objects.get(sumario="Novo problema")
        self.assertEqual(self.client.session.get("ticket_sucesso_id"), novo.id)


class ErrosCriacaoTicketTests(TestCase):
    """Feedback de erro no fluxo de criação: erro de banco visível inline,
    form inválido com alerta estático, GET sem erros."""

    def setUp(self):
        self.client = Client()
        self.user = Cliente.objects.create_user(
            email="err@acme.com", username="err", password="123",
            location="ACME", person_id="P01",
        )
        self.user.precisa_trocar_senha = False
        self.user.save()
        self.ambiente = Ambiente.objects.create(nome_ambiente="ERP", numero_ativo="008")
        self.ambiente.clientes.add(self.user)
        self.client.force_login(self.user)

    def _docx(self, nome="req.docx"):
        return SimpleUploadedFile(
            nome, b"PK\x03\x04docxbytes",
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )

    def _png(self, nome="ev.png"):
        return SimpleUploadedFile(nome, b"\x89PNG\r\n\x1a\nbytes", content_type="image/png")

    def _data_valida(self, **extra):
        data = {
            "sumario": "Erro no ERP",
            "descricao": "Trava ao salvar",
            "prioridade": "2",
            "ambiente": self.ambiente.id,
            "documento_requisicao": self._docx(),
        }
        data.update(extra)
        return data

    @patch("tickets.views.TicketAnexo.objects.create", side_effect=Exception("db down"))
    def test_erro_persistencia_mostra_mensagem(self, mock_create):
        # POST válido com evidência -> create() lança -> rollback, re-render 200
        # com a mensagem de erro (antes engolida) visível INLINE no card.
        resp = self.client.post(
            reverse("tickets:criar_ticket"), self._data_valida(arquivo=self._png())
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Ticket.objects.filter(sumario="Erro no ERP").exists())
        self.assertContains(resp, "Ocorreu um erro ao guardar")
        self.assertContains(resp, "telefone ou chat")

    def test_form_invalido_mostra_alerta(self):
        # POST sem documento_requisicao (obrigatório) -> form inválido.
        data = {
            "sumario": "x", "descricao": "y",
            "prioridade": "2", "ambiente": self.ambiente.id,
        }
        resp = self.client.post(reverse("tickets:criar_ticket"), data)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "generalErrorAlert")
        self.assertContains(resp, "corrija os campos destacados")

    def test_get_inicial_sem_erros(self):
        resp = self.client.get(reverse("tickets:criar_ticket"))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "corrija os campos destacados")
        self.assertNotContains(resp, "Ocorreu um erro ao guardar")


import tempfile


class LogTailFilesTest(SimpleTestCase):
    def test_log_basename_vem_do_settings(self):
        self.assertEqual(logtail.LOG_BASENAME, "portal_suporte.log")

    def test_resolve_rejeita_traversal(self):
        for nome in ["../../etc/passwd", "/etc/passwd", "foo.log", "portal_suporte.log.99"]:
            with self.assertRaises(Http404):
                logtail.resolve_log_path(nome)

    def test_resolve_aceita_nome_conhecido(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "portal_suporte.log"), "w").close()
            with override_settings(BASE_DIR=d):
                caminho = logtail.resolve_log_path("portal_suporte.log")
                self.assertEqual(caminho, os.path.join(d, "portal_suporte.log"))

    def test_resolve_404_se_nome_valido_mas_arquivo_ausente(self):
        with tempfile.TemporaryDirectory() as d:
            with override_settings(BASE_DIR=d):
                with self.assertRaises(Http404):
                    logtail.resolve_log_path("portal_suporte.log")

    def test_available_lista_ativo_e_rotacionados_existentes(self):
        with tempfile.TemporaryDirectory() as d:
            for nome in ["portal_suporte.log", "portal_suporte.log.1", "portal_suporte.log.3"]:
                open(os.path.join(d, nome), "w").close()
            with override_settings(BASE_DIR=d):
                self.assertEqual(
                    logtail.available_log_files(),
                    ["portal_suporte.log", "portal_suporte.log.1", "portal_suporte.log.3"],
                )

    def test_tail_lines_retorna_ultimas_n(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.log")
            with open(p, "w", encoding="utf-8") as f:
                f.write("l1\nl2\nl3\nl4\n")
            self.assertEqual(logtail.tail_lines(p, 2), ["l3", "l4"])

    def test_tail_lines_arquivo_menor_que_n(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.log")
            with open(p, "w", encoding="utf-8") as f:
                f.write("only\n")
            self.assertEqual(logtail.tail_lines(p, 200), ["only"])


class LogTailStreamTest(SimpleTestCase):
    def _drain(self, gen) -> list[str]:
        return list(gen)

    def test_emite_linhas_existentes_desde_pos(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.log")
            with open(p, "wb") as f:
                f.write(b"linha A\nlinha B\n")
            saida = self._drain(
                logtail.stream_events(p, 0, duration=0.05, poll_interval=0.01)
            )
            texto = "".join(saida)
            self.assertIn("data: linha A\n\n", texto)
            self.assertIn("data: linha B\n\n", texto)

    def test_emite_evento_pos_com_offset(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.log")
            with open(p, "wb") as f:
                f.write(b"abc\n")  # 4 bytes
            saida = "".join(
                logtail.stream_events(p, 0, duration=0.05, poll_interval=0.01)
            )
            self.assertIn("event: pos\ndata: 4\n\n", saida)

    def test_comeca_do_pos_e_ignora_anteriores(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.log")
            with open(p, "wb") as f:
                f.write(b"velha\nnova\n")  # "velha\n" = 6 bytes
            saida = "".join(
                logtail.stream_events(p, 6, duration=0.05, poll_interval=0.01)
            )
            self.assertIn("data: nova\n\n", saida)
            self.assertNotIn("velha", saida)

    def test_detecta_rotacao_quando_arquivo_encolhe(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.log")
            with open(p, "wb") as f:
                f.write(b"pouco\n")  # 6 bytes
            saida = "".join(
                logtail.stream_events(p, 999, duration=0.05, poll_interval=0.01)
            )
            self.assertIn("event: rotated\ndata: 0\n\n", saida)
            self.assertIn("data: pouco\n\n", saida)


class LogsViewTest(TestCase):
    def setUp(self):
        User = get_user_model()
        self.superuser = User.objects.create_superuser(
            username="root", email="root@itconsol.com", password="x"
        )
        self.comum = User.objects.create_user(
            username="joao", email="joao@empresa.com", password="x"
        )

    def _garante_log_ativo(self):
        from django.conf import settings
        caminho = os.path.join(str(settings.BASE_DIR), logtail.LOG_BASENAME)
        if not os.path.isfile(caminho):
            open(caminho, "a", encoding="utf-8").close()

    def test_anonimo_redireciona_login(self):
        resp = self.client.get(reverse("tickets:logs_viewer"))
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login/", resp["Location"])

    def test_usuario_comum_404(self):
        self.client.force_login(self.comum)
        resp = self.client.get(reverse("tickets:logs_viewer"))
        self.assertEqual(resp.status_code, 404)

    def test_superuser_200_e_usa_template(self):
        self.client.force_login(self.superuser)
        resp = self.client.get(reverse("tickets:logs_viewer"))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "tickets/logs_viewer.html")
        self.assertContains(resp, 'id="log-container"')
        self.assertContains(resp, "new EventSource")
        self.assertIn("top_offset", resp.context)
        self.assertContains(resp, "carregarHistorico")

    def test_stream_content_type_e_headers(self):
        self._garante_log_ativo()
        self.client.force_login(self.superuser)
        resp = self.client.get(
            reverse("tickets:logs_stream"),
            {"file": logtail.LOG_BASENAME, "pos": "0", "duration": "0.01"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "text/event-stream")
        self.assertEqual(resp["X-Accel-Buffering"], "no")
        b"".join(resp.streaming_content)  # drena o generator

    def test_stream_arquivo_invalido_404(self):
        self.client.force_login(self.superuser)
        resp = self.client.get(
            reverse("tickets:logs_stream"), {"file": "../../etc/passwd"}
        )
        self.assertEqual(resp.status_code, 404)


class LogsHistoryViewTest(TestCase):
    def setUp(self):
        User = get_user_model()
        self.superuser = User.objects.create_superuser(
            username="root2", email="root2@itconsol.com", password="x"
        )
        self.comum = User.objects.create_user(
            username="joao2", email="joao2@empresa.com", password="x"
        )

    def _escreve(self, d, nome, conteudo: bytes) -> int:
        p = os.path.join(d, nome)
        with open(p, "wb") as f:
            f.write(conteudo)
        return os.path.getsize(p)

    def test_comum_404(self):
        with tempfile.TemporaryDirectory() as d, override_settings(BASE_DIR=d):
            self._escreve(d, logtail.LOG_BASENAME, b"a\n")
            self.client.force_login(self.comum)
            resp = self.client.get(reverse("tickets:logs_history"), {"file": logtail.LOG_BASENAME})
            self.assertEqual(resp.status_code, 404)

    def test_traversal_404(self):
        with tempfile.TemporaryDirectory() as d, override_settings(BASE_DIR=d):
            self.client.force_login(self.superuser)
            resp = self.client.get(reverse("tickets:logs_history"), {"file": "../../etc/passwd"})
            self.assertEqual(resp.status_code, 404)

    def test_retorna_linhas_e_cursor(self):
        with tempfile.TemporaryDirectory() as d, override_settings(BASE_DIR=d):
            size = self._escreve(d, logtail.LOG_BASENAME, b"a\nb\nc\nd\n")
            self.client.force_login(self.superuser)
            resp = self.client.get(reverse("tickets:logs_history"), {
                "file": logtail.LOG_BASENAME, "offset": str(size), "n": "2",
            })
            self.assertEqual(resp.status_code, 200)
            dados = resp.json()
            self.assertEqual(dados["lines"], ["c", "d"])
            self.assertEqual(dados["cursor"], {"file": logtail.LOG_BASENAME, "offset": 4})

    def test_fim_do_arquivo_sem_rotacionado_cursor_null(self):
        with tempfile.TemporaryDirectory() as d, override_settings(BASE_DIR=d):
            self._escreve(d, logtail.LOG_BASENAME, b"a\nb\n")  # só o ativo existe
            self.client.force_login(self.superuser)
            resp = self.client.get(reverse("tickets:logs_history"), {
                "file": logtail.LOG_BASENAME, "offset": "4", "n": "500",
            })
            dados = resp.json()
            self.assertEqual(dados["lines"], ["a", "b"])
            self.assertIsNone(dados["cursor"])

    def test_rollover_para_rotacionado(self):
        with tempfile.TemporaryDirectory() as d, override_settings(BASE_DIR=d):
            self._escreve(d, logtail.LOG_BASENAME, b"novo1\nnovo2\n")
            tam_rot = self._escreve(d, f"{logtail.LOG_BASENAME}.1", b"velho1\nvelho2\n")
            self.client.force_login(self.superuser)
            # offset = EOF do ativo → esgota o ativo; cursor deve rolar pro .1 no EOF dele
            resp = self.client.get(reverse("tickets:logs_history"), {
                "file": logtail.LOG_BASENAME, "offset": "12", "n": "500",
            })
            dados = resp.json()
            self.assertEqual(dados["lines"], ["novo1", "novo2"])
            self.assertEqual(dados["cursor"]["file"], f"{logtail.LOG_BASENAME}.1")
            self.assertEqual(dados["cursor"]["offset"], tam_rot)

    def test_n_limitado_a_2000(self):
        with tempfile.TemporaryDirectory() as d, override_settings(BASE_DIR=d):
            self._escreve(d, logtail.LOG_BASENAME, b"a\nb\n")
            self.client.force_login(self.superuser)
            resp = self.client.get(reverse("tickets:logs_history"), {
                "file": logtail.LOG_BASENAME, "offset": "4", "n": "99999",
            })
            self.assertEqual(resp.status_code, 200)  # não estoura, n é limitado internamente

    def test_offset_gigante_e_clampado(self):
        # offset absurdo (ataque de worker-hang) deve ser clampado ao tamanho do
        # arquivo e responder rápido, retornando o conteúdo real.
        with tempfile.TemporaryDirectory() as d, override_settings(BASE_DIR=d):
            self._escreve(d, logtail.LOG_BASENAME, b"a\nb\nc\n")
            self.client.force_login(self.superuser)
            resp = self.client.get(reverse("tickets:logs_history"), {
                "file": logtail.LOG_BASENAME, "offset": "10000000000000000000", "n": "500",
            })
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["lines"], ["a", "b", "c"])


class ReadLinesBeforeTest(SimpleTestCase):
    def _escreve(self, d, nome, conteudo):
        p = os.path.join(d, nome)
        with open(p, "wb") as f:
            f.write(conteudo)
        return p

    def test_ultimas_n_a_partir_do_fim(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._escreve(d, "x.log", b"l1\nl2\nl3\nl4\n")
            linhas, start = logtail.read_lines_before(p, os.path.getsize(p), 2)
            self.assertEqual(linhas, ["l3", "l4"])
            # start aponta pro começo de "l3" = após "l1\nl2\n" = 6 bytes
            self.assertEqual(start, 6)

    def test_arquivo_menor_que_n_retorna_tudo_e_start_zero(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._escreve(d, "x.log", b"a\nb\n")
            linhas, start = logtail.read_lines_before(p, os.path.getsize(p), 500)
            self.assertEqual(linhas, ["a", "b"])
            self.assertEqual(start, 0)

    def test_end_offset_zero(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._escreve(d, "x.log", b"a\nb\n")
            self.assertEqual(logtail.read_lines_before(p, 0, 10), ([], 0))

    def test_encadeamento_sem_gap_nem_duplicata(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._escreve(d, "x.log", b"l1\nl2\nl3\nl4\nl5\n")
            size = os.path.getsize(p)
            b1, s1 = logtail.read_lines_before(p, size, 2)   # l4,l5
            b2, s2 = logtail.read_lines_before(p, s1, 2)      # l2,l3
            b3, s3 = logtail.read_lines_before(p, s2, 2)      # l1
            self.assertEqual(b1, ["l4", "l5"])
            self.assertEqual(b2, ["l2", "l3"])
            self.assertEqual(b3, ["l1"])
            self.assertEqual(s3, 0)

    def test_bloco_maior_que_64k_pega_ultimas_n(self):
        with tempfile.TemporaryDirectory() as d:
            conteudo = b"".join(b"linha%05d\n" % i for i in range(20000))  # ~160KB
            p = self._escreve(d, "x.log", conteudo)
            linhas, _ = logtail.read_lines_before(p, os.path.getsize(p), 3)
            self.assertEqual(linhas, ["linha19997", "linha19998", "linha19999"])

    def test_decodifica_utf8_com_replace(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._escreve(d, "x.log", b"ok\n\xff\xfe ruim\n")
            linhas, _ = logtail.read_lines_before(p, os.path.getsize(p), 1)
            self.assertEqual(len(linhas), 1)
            self.assertIn("ruim", linhas[0])  # bytes inválidos viram , não quebra


class OlderFileTest(SimpleTestCase):
    def test_pula_inexistentes_e_encadeia(self):
        with tempfile.TemporaryDirectory() as d:
            for nome in ["portal_suporte.log", "portal_suporte.log.1", "portal_suporte.log.3"]:
                open(os.path.join(d, nome), "w").close()
            with override_settings(BASE_DIR=d):
                self.assertEqual(logtail.older_file("portal_suporte.log"), "portal_suporte.log.1")
                # .2 não existe → pula pra .3
                self.assertEqual(logtail.older_file("portal_suporte.log.1"), "portal_suporte.log.3")
                self.assertIsNone(logtail.older_file("portal_suporte.log.3"))

    def test_nome_fora_da_whitelist(self):
        with tempfile.TemporaryDirectory() as d:
            with override_settings(BASE_DIR=d):
                self.assertIsNone(logtail.older_file("qualquer.txt"))


class NotificarNovoTicketServiceTests(TestCase):
    """NotificationService.notificar_novo_ticket: sino + e-mail pro grupo lider_suporte."""

    def setUp(self):
        self.grupo = Group.objects.create(name="lider_suporte")

        self.criador = Cliente.objects.create_user(
            email="abre@acme.com", username="abre", password="123",
        )
        self.lider1 = Cliente.objects.create_user(
            email="lider1@itconsol.com", username="lider1", password="123",
            first_name="Lia",
        )
        self.lider2 = Cliente.objects.create_user(
            email="lider2@itconsol.com", username="lider2", password="123",
        )
        self.lider1.groups.add(self.grupo)
        self.lider2.groups.add(self.grupo)

        self.ticket = Ticket.objects.create(
            cliente=self.criador, sumario="ERP travando", descricao="Trava ao salvar NF",
        )

    def test_cria_sino_para_cada_lider(self):
        NotificationService.notificar_novo_ticket(self.ticket)
        notifs = Notificacao.objects.filter(tipo="novo_ticket")
        self.assertEqual(notifs.count(), 2)
        destinatarios = {n.destinatario for n in notifs}
        self.assertEqual(destinatarios, {self.lider1, self.lider2})
        n = notifs.first()
        self.assertEqual(n.titulo, "Novo Ticket")
        self.assertEqual(n.ticket, self.ticket)
        self.assertIn("ERP travando", n.mensagem)
        self.assertEqual(
            n.link, reverse("tickets:detalhe_ticket", kwargs={"pk": self.ticket.pk})
        )

    def test_envia_email_para_cada_lider(self):
        NotificationService.notificar_novo_ticket(self.ticket)
        self.assertEqual(len(mail.outbox), 2)
        destinos = {m.to[0] for m in mail.outbox}
        self.assertEqual(destinos, {"lider1@itconsol.com", "lider2@itconsol.com"})
        self.assertIn(f"#{self.ticket.id}", mail.outbox[0].subject)
        self.assertIn("Novo ticket", mail.outbox[0].subject)

    def test_assunto_usa_maximo_id_quando_existe(self):
        self.ticket.maximo_id = "2277"
        self.ticket.save(update_fields=["maximo_id"])
        NotificationService.notificar_novo_ticket(self.ticket)
        self.assertIn("#2277", mail.outbox[0].subject)

    def test_criador_lider_nao_recebe(self):
        self.criador.groups.add(self.grupo)
        NotificationService.notificar_novo_ticket(self.ticket)
        self.assertEqual(Notificacao.objects.filter(destinatario=self.criador).count(), 0)
        destinos = {m.to[0] for m in mail.outbox}
        self.assertNotIn("abre@acme.com", destinos)

    def test_lider_sem_email_recebe_so_sino(self):
        self.lider2.email = ""
        self.lider2.save(update_fields=["email"])
        NotificationService.notificar_novo_ticket(self.ticket)
        self.assertEqual(Notificacao.objects.filter(tipo="novo_ticket").count(), 2)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["lider1@itconsol.com"])

    def test_sem_lideres_e_noop(self):
        self.grupo.cliente_groups.clear()
        NotificationService.notificar_novo_ticket(self.ticket)
        self.assertEqual(Notificacao.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

    def test_html_escapado_no_corpo(self):
        self.ticket.sumario = "<script>alert(1)</script>"
        self.ticket.save(update_fields=["sumario"])
        NotificationService.notificar_novo_ticket(self.ticket)
        self.assertNotIn("<script>", mail.outbox[0].body)
        self.assertIn("&lt;script&gt;", mail.outbox[0].body)

    def test_mensagem_do_sino_respeita_max_length(self):
        self.criador.first_name = "A" * 150
        self.criador.last_name = "B" * 150
        self.criador.save(update_fields=["first_name", "last_name"])
        NotificationService.notificar_novo_ticket(self.ticket)
        notifs = Notificacao.objects.filter(tipo="novo_ticket")
        self.assertEqual(notifs.count(), 2)
        for n in notifs:
            self.assertLessEqual(len(n.mensagem), 255)


class CriarTicketNotificaLideresTests(TestCase):
    """View criar_ticket notifica o grupo lider_suporte após a integração Maximo."""

    def setUp(self):
        self.client = Client()
        self.user = Cliente.objects.create_user(
            email="abre@acme.com", username="abre", password="123",
            location="ACME", person_id="P01",
        )
        self.user.precisa_trocar_senha = False
        self.user.save()
        self.ambiente = Ambiente.objects.create(nome_ambiente="ERP", numero_ativo="008")
        self.ambiente.clientes.add(self.user)
        self.client.force_login(self.user)

        self.grupo = Group.objects.create(name="lider_suporte")
        self.lider = Cliente.objects.create_user(
            email="lider@itconsol.com", username="lider", password="123",
        )
        self.lider.groups.add(self.grupo)

    def _docx(self, nome="req.docx"):
        return SimpleUploadedFile(
            nome, b"PK\x03\x04docxbytes",
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )

    def _post_valido(self):
        data = {
            "sumario": "Erro no ERP",
            "descricao": "Trava ao salvar",
            "prioridade": "2",
            "ambiente": self.ambiente.id,
            "documento_requisicao": self._docx(),
        }
        return self.client.post(reverse("tickets:criar_ticket"), data)

    @patch("tickets.views.MaximoEmailService.enviar_ticket_maximo")
    @patch("tickets.views.MaximoSenderService.criar_sr")
    def test_rest_ok_notifica_com_numero_sr(self, mock_criar, mock_email):
        mock_criar.return_value = {"ticketid": "2277", "href": "https://mx/_ABC--"}
        resp = self._post_valido()
        self.assertRedirects(resp, reverse("tickets:ticket_sucesso"))

        notifs = Notificacao.objects.filter(tipo="novo_ticket", destinatario=self.lider)
        self.assertEqual(notifs.count(), 1)

        emails_lider = [m for m in mail.outbox if m.to == ["lider@itconsol.com"]]
        self.assertEqual(len(emails_lider), 1)
        self.assertIn("#2277", emails_lider[0].subject)

    @patch("tickets.views.MaximoEmailService.enviar_ticket_maximo")
    @patch("tickets.views.MaximoSenderService.criar_sr", return_value=None)
    def test_fallback_email_notifica_com_id_interno(self, mock_criar, mock_email):
        resp = self._post_valido()
        self.assertRedirects(resp, reverse("tickets:ticket_sucesso"))
        ticket = Ticket.objects.get(sumario="Erro no ERP")

        self.assertEqual(
            Notificacao.objects.filter(tipo="novo_ticket", destinatario=self.lider).count(), 1
        )
        emails_lider = [m for m in mail.outbox if m.to == ["lider@itconsol.com"]]
        self.assertEqual(len(emails_lider), 1)
        self.assertIn(f"#{ticket.id}", emails_lider[0].subject)

    @patch("tickets.views.NotificationService.notificar_novo_ticket", side_effect=Exception("boom"))
    @patch("tickets.views.MaximoEmailService.enviar_ticket_maximo")
    @patch("tickets.views.MaximoSenderService.criar_sr")
    def test_falha_na_notificacao_nao_quebra_criacao(self, mock_criar, mock_email, mock_notif):
        mock_criar.return_value = {"ticketid": "2277", "href": "https://mx/_ABC--"}
        resp = self._post_valido()
        self.assertRedirects(resp, reverse("tickets:ticket_sucesso"))
        self.assertTrue(Ticket.objects.filter(sumario="Erro no ERP").exists())


class DetalheSolicitadoPorTests(TestCase):
    """Card lateral do detalhe exibe 'Solicitado por' com o nome de quem abriu."""

    def setUp(self):
        self.client = Client()
        self.dono = Cliente.objects.create_user(
            email="dono@teste.com", username="dono.solicitante", password="123",
            first_name="Maria", last_name="Silva",
        )
        self.dono.precisa_trocar_senha = False
        self.dono.save()
        self.ticket = Ticket.objects.create(
            cliente=self.dono, sumario="Erro X", descricao="detalhe"
        )
        self.client.force_login(self.dono)

    def _get_detalhe(self):
        return self.client.get(
            reverse("tickets:detalhe_ticket", kwargs={"pk": self.ticket.pk})
        )

    def test_exibe_solicitado_por_com_nome_completo(self):
        response = self._get_detalhe()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Solicitado por")
        self.assertContains(response, "Maria Silva")

    def test_fallback_para_username_sem_nome(self):
        self.dono.first_name = ""
        self.dono.last_name = ""
        self.dono.save(update_fields=["first_name", "last_name"])
        response = self._get_detalhe()
        self.assertContains(response, "Solicitado por")
        self.assertContains(response, "dono.solicitante")


class InteracaoEdicaoModelTests(TestCase):
    def setUp(self):
        self.autor = Cliente.objects.create(email="a@teste.com", username="autor")
        self.outro = Cliente.objects.create(email="b@teste.com", username="outro")
        self.ticket = Ticket.objects.create(
            cliente=self.autor, sumario="S", descricao="D", maximo_id="SR1"
        )
        self.interacao = TicketInteracao.objects.create(
            ticket=self.ticket, autor=self.autor, mensagem="original"
        )

    def test_foi_editado_falso_por_padrao(self):
        self.assertFalse(self.interacao.foi_editado)

    def test_foi_editado_verdadeiro_apos_marcar(self):
        self.interacao.editado_em = timezone.now()
        self.assertTrue(self.interacao.foi_editado)

    def test_pode_editar_autor_dentro_da_janela(self):
        self.assertTrue(self.interacao.pode_editar(self.autor))

    def test_nao_pode_editar_outro_usuario(self):
        self.assertFalse(self.interacao.pode_editar(self.outro))

    def test_nao_pode_editar_fora_da_janela(self):
        self.interacao.data_criacao = timezone.now() - timedelta(hours=25)
        self.interacao.save(update_fields=["data_criacao"])
        self.interacao.refresh_from_db()
        self.assertFalse(self.interacao.pode_editar(self.autor))


class PodeEditarFiltroTests(TestCase):
    def setUp(self):
        self.autor = Cliente.objects.create(email="a2@teste.com", username="autor2")
        self.outro = Cliente.objects.create(email="b2@teste.com", username="outro2")
        self.ticket = Ticket.objects.create(cliente=self.autor, sumario="S", descricao="D")
        self.interacao = TicketInteracao.objects.create(
            ticket=self.ticket, autor=self.autor, mensagem="x"
        )

    def test_filtro_true_para_autor(self):
        from tickets.templatetags.ticket_tags import pode_editar
        self.assertTrue(pode_editar(self.interacao, self.autor))

    def test_filtro_false_para_outro(self):
        from tickets.templatetags.ticket_tags import pode_editar
        self.assertFalse(pode_editar(self.interacao, self.outro))


class EditarInteracaoViewTests(TestCase):
    def setUp(self):
        self.autor = Cliente.objects.create_user(
            email="a3@teste.com", username="autor3", password="senha12345"
        )
        self.outro = Cliente.objects.create_user(
            email="b3@teste.com", username="outro3", password="senha12345"
        )
        self.ticket = Ticket.objects.create(
            cliente=self.autor, sumario="S", descricao="D", maximo_id="SR9"
        )
        self.interacao = TicketInteracao.objects.create(
            ticket=self.ticket, autor=self.autor, mensagem="texto original"
        )
        self.url = reverse("tickets:editar_interacao", args=[self.interacao.id])

    def _ajax(self, user):
        self.client.force_login(user)
        return self.client.post(
            self.url,
            data={"mensagem": "texto novo"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

    @patch("tickets.views.MaximoSenderService")
    def test_autor_edita_com_sucesso(self, mock_maximo):
        resp = self._ajax(self.autor)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "success")
        self.interacao.refresh_from_db()
        self.assertEqual(self.interacao.mensagem, "texto novo")
        self.assertIsNotNone(self.interacao.editado_em)
        mock_maximo.enviar_interacao.assert_not_called()

    def test_nao_autor_recebe_403(self):
        resp = self._ajax(self.outro)
        self.assertEqual(resp.status_code, 403)
        self.interacao.refresh_from_db()
        self.assertEqual(self.interacao.mensagem, "texto original")

    def test_fora_da_janela_recebe_403(self):
        self.interacao.data_criacao = timezone.now() - timedelta(hours=25)
        self.interacao.save(update_fields=["data_criacao"])
        resp = self._ajax(self.autor)
        self.assertEqual(resp.status_code, 403)

    def test_mensagem_vazia_recebe_400(self):
        self.client.force_login(self.autor)
        resp = self.client.post(
            self.url,
            data={"mensagem": "   "},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("mensagem", resp.json()["errors"])


class ColegasNotificadosModelTest(TestCase):
    def test_ticket_tem_m2m_colegas_notificados(self):
        dono = Cliente.objects.create_user(
            username="dono", email="dono@empresa.com", password="x", location="PAMPA"
        )
        colega = Cliente.objects.create_user(
            username="colega", email="colega@empresa.com", password="x", location="PAMPA"
        )
        amb = Ambiente.objects.create(nome_ambiente="Prod", numero_ativo="A1")
        ticket = Ticket.objects.create(
            cliente=dono, ambiente=amb, sumario="s", descricao="d", prioridade="3"
        )
        ticket.colegas_notificados.add(colega)
        self.assertIn(colega, ticket.colegas_notificados.all())
        self.assertIn(ticket, colega.tickets_acompanhando_como_colega.all())


class ColegasHelpersTest(TestCase):
    def setUp(self):
        self.g_cons = Group.objects.create(name="Consultores")
        self.g_lider = Group.objects.create(name="lider_suporte")
        self.amb = Ambiente.objects.create(nome_ambiente="Prod", numero_ativo="A1")
        self.dono = Cliente.objects.create_user(
            username="dono", email="dono@empresa.com", password="x", location="PAMPA"
        )
        self.ticket = Ticket.objects.create(
            cliente=self.dono, ambiente=self.amb, sumario="s", descricao="d", prioridade="3"
        )
        self.colega = Cliente.objects.create_user(
            username="colega", email="colega@empresa.com", password="x", location="PAMPA"
        )
        self.gmail = Cliente.objects.create_user(
            username="gm", email="alguem@gmail.com", password="x", location="PAMPA"
        )
        self.outra = Cliente.objects.create_user(
            username="outra", email="x@abl.com", password="x", location="ABL"
        )
        self.consultor = Cliente.objects.create_user(
            username="cons", email="c@empresa.com", password="x", location="PAMPA"
        )
        self.consultor.groups.add(self.g_cons)
        self.staff = Cliente.objects.create_user(
            username="stf", email="s@empresa.com", password="x", location="PAMPA", is_staff=True
        )

    def test_pode_gerenciar_colegas(self):
        from tickets.views import _pode_gerenciar_colegas
        self.assertTrue(_pode_gerenciar_colegas(self.dono, self.ticket))
        self.assertTrue(_pode_gerenciar_colegas(self.staff, self.ticket))
        self.assertFalse(_pode_gerenciar_colegas(self.colega, self.ticket))

    def test_colegas_elegiveis_filtra_empresa_e_equipe(self):
        from tickets.views import _colegas_elegiveis
        elegiveis = list(_colegas_elegiveis(self.ticket))
        self.assertIn(self.colega, elegiveis)
        self.assertNotIn(self.dono, elegiveis)
        self.assertNotIn(self.gmail, elegiveis)
        self.assertNotIn(self.outra, elegiveis)
        self.assertNotIn(self.consultor, elegiveis)
        self.assertNotIn(self.staff, elegiveis)

    def test_colegas_elegiveis_location_vazia(self):
        from tickets.views import _colegas_elegiveis
        self.dono.location = ""
        self.dono.save()
        self.assertEqual(list(_colegas_elegiveis(self.ticket)), [])


class GerenciarColegasViewTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.amb = Ambiente.objects.create(nome_ambiente="Prod", numero_ativo="A1")
        self.dono = Cliente.objects.create_user(
            username="dono", email="dono@empresa.com", password="x", location="PAMPA"
        )
        self.colega = Cliente.objects.create_user(
            username="colega", email="colega@empresa.com", password="x", location="PAMPA"
        )
        self.intruso = Cliente.objects.create_user(
            username="intruso", email="i@abl.com", password="x", location="ABL"
        )
        self.ticket = Ticket.objects.create(
            cliente=self.dono, ambiente=self.amb, sumario="s", descricao="d", prioridade="3"
        )
        cache.clear()

    def _url(self):
        return reverse("tickets:gerenciar_colegas", args=[self.ticket.id])

    def test_dono_salva_colega_valido(self):
        self.client.force_login(self.dono)
        resp = self.client.post(
            self._url(), {"colegas": [self.colega.id]},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["total"], 1)
        self.assertIn(self.colega, self.ticket.colegas_notificados.all())

    def test_id_de_fora_da_empresa_descartado(self):
        self.client.force_login(self.dono)
        resp = self.client.post(
            self._url(), {"colegas": [self.intruso.id]},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp.json()["total"], 0)
        self.assertNotIn(self.intruso, self.ticket.colegas_notificados.all())

    def test_nao_autorizado_recebe_403(self):
        self.client.force_login(self.colega)
        resp = self.client.post(
            self._url(), {"colegas": [self.colega.id]},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp.status_code, 403)

    @override_settings(RATELIMIT_ENABLE=True)
    def test_flood_colegas_bloqueado_por_ratelimit(self):
        self.client.force_login(self.dono)
        for _ in range(10):
            ok = self.client.post(
                self._url(), {"colegas": [self.colega.id]},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
            self.assertEqual(ok.status_code, 200)
        resp = self.client.post(
            self._url(), {"colegas": [self.colega.id]},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp.json()["status"], "error")


class ColegasNotificacaoTest(TestCase):
    def setUp(self):
        self.amb = Ambiente.objects.create(nome_ambiente="Prod", numero_ativo="A1")
        self.dono = Cliente.objects.create_user(
            username="dono", email="dono@empresa.com", password="x", location="PAMPA"
        )
        self.colega = Cliente.objects.create_user(
            username="colega", email="colega@empresa.com", password="x", location="PAMPA"
        )
        self.ticket = Ticket.objects.create(
            cliente=self.dono, ambiente=self.amb, sumario="s", descricao="d",
            prioridade="3", maximo_id="SR123",
        )
        self.ticket.colegas_notificados.add(self.colega)

    def test_colega_recebe_sino_e_email_em_nova_interacao(self):
        interacao = TicketInteracao.objects.create(
            ticket=self.ticket, autor=self.dono, mensagem="oi"
        )
        NotificationService.notificar_nova_interacao(self.ticket, interacao)
        self.assertTrue(
            Notificacao.objects.filter(destinatario=self.colega, tipo="mensagem").exists()
        )
        destinatarios_email = [addr for m in mail.outbox for addr in m.to]
        self.assertIn(self.colega.email, destinatarios_email)

    def test_autor_colega_nao_recebe_a_propria_mensagem(self):
        interacao = TicketInteracao.objects.create(
            ticket=self.ticket, autor=self.colega, mensagem="fui eu"
        )
        NotificationService.notificar_nova_interacao(self.ticket, interacao)
        self.assertFalse(
            Notificacao.objects.filter(destinatario=self.colega, tipo="mensagem").exists()
        )

    def test_colega_recebe_em_mudanca_de_status(self):
        NotificationService.notificar_mudanca_status(self.ticket, "Novo")
        self.assertTrue(
            Notificacao.objects.filter(destinatario=self.colega, tipo="status").exists()
        )
        self.assertTrue(
            Notificacao.objects.filter(destinatario=self.dono, tipo="status").exists()
        )
        destinatarios_email = [addr for m in mail.outbox for addr in m.to]
        self.assertIn(self.colega.email, destinatarios_email)
        self.assertIn(self.dono.email, destinatarios_email)


class DetalheColegasContextTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.amb = Ambiente.objects.create(nome_ambiente="Prod", numero_ativo="A1")
        self.dono = Cliente.objects.create_user(
            username="dono", email="dono@empresa.com", password="x", location="PAMPA"
        )
        self.colega = Cliente.objects.create_user(
            username="colega", email="colega@empresa.com", password="x", location="PAMPA"
        )
        self.ticket = Ticket.objects.create(
            cliente=self.dono, ambiente=self.amb, sumario="s", descricao="d",
            prioridade="3", maximo_id="SR9",
        )

    # Texto do cabeçalho do card — só existe dentro do bloco {% if %} do card,
    # ao contrário de "form-colegas" que aparece sempre no <script> inline.
    HEADER_CARD = "Adicionar seguidores ao chamado"

    def test_dono_ve_card_colegas(self):
        self.client.force_login(self.dono)
        resp = self.client.get(reverse("tickets:detalhe_ticket", args=[self.ticket.id]))
        self.assertTrue(resp.context["pode_gerenciar_colegas"])
        self.assertIn(self.colega, list(resp.context["colegas_disponiveis"]))
        self.assertContains(resp, self.HEADER_CARD)

    def test_colega_comum_nao_ve_card(self):
        self.client.force_login(self.colega)
        resp = self.client.get(reverse("tickets:detalhe_ticket", args=[self.ticket.id]))
        self.assertFalse(resp.context["pode_gerenciar_colegas"])
        self.assertNotContains(resp, self.HEADER_CARD)

    def test_empresa_com_um_usuario_nao_mostra_card(self):
        # Empresa com um único usuário: sem colegas elegíveis, o card fica oculto
        # mesmo para o dono (que tem permissão de gerenciar).
        solo = Cliente.objects.create_user(
            username="solo", email="solo@solo.com", password="x", location="SOLO"
        )
        ticket = Ticket.objects.create(
            cliente=solo, ambiente=self.amb, sumario="s", descricao="d",
            prioridade="3", maximo_id="SR-SOLO",
        )
        self.client.force_login(solo)
        resp = self.client.get(reverse("tickets:detalhe_ticket", args=[ticket.id]))
        self.assertTrue(resp.context["pode_gerenciar_colegas"])
        self.assertFalse(resp.context["colegas_disponiveis"])
        self.assertNotContains(resp, self.HEADER_CARD)


class ThrottleHelperTests(TestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        self.user = Cliente.objects.create_user(
            email="thr@teste.com", username="thr", password="x"
        )

    def test_resposta_429_ajax_devolve_json(self):
        from tickets.throttle import resposta_429
        req = self.factory.post("/x", HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        resp = resposta_429(req)
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp["Content-Type"], "application/json")

    def test_resposta_429_navegacao_devolve_texto(self):
        from tickets.throttle import resposta_429
        req = self.factory.post("/x")
        resp = resposta_429(req)
        self.assertEqual(resp.status_code, 429)
        self.assertIn("text/plain", resp["Content-Type"])
        self.assertIn("Muitas requisi", resp.content.decode("utf-8"))

    @override_settings(RATELIMIT_ENABLE=True)
    def test_throttle_bloqueia_no_estouro(self):
        from tickets.throttle import throttle

        @throttle("1/m")
        def view(request):
            return HttpResponse("ok")

        req1 = self.factory.post("/x"); req1.user = self.user
        req2 = self.factory.post("/x"); req2.user = self.user
        self.assertEqual(view(req1).status_code, 200)
        self.assertEqual(view(req2).status_code, 429)


@override_settings(RATELIMIT_ENABLE=True)
class RateLimitPostTests(TestCase):
    """Rate limit nos endpoints POST caros: acima do rate -> 429."""

    def setUp(self):
        cache.clear()
        self.client = Client()
        self.user = Cliente.objects.create_user(
            email="rl@teste.com", username="rl", password="x", location="CORP"
        )
        self.user.precisa_trocar_senha = False
        self.user.save()
        self.client.force_login(self.user)
        self.ticket = Ticket.objects.create(
            cliente=self.user, sumario="s", descricao="d", maximo_id="SR-RL"
        )

    def test_flood_criar_ticket(self):
        url = reverse("tickets:criar_ticket")
        for _ in range(5):
            r = self.client.post(url, {})  # form inválido: barato, sem Maximo
            self.assertNotEqual(r.status_code, 429)
        self.assertEqual(self.client.post(url, {}).status_code, 429)

    def test_flood_enviar_mensagem(self):
        url = reverse("tickets:detalhe_ticket", kwargs={"pk": self.ticket.pk})
        for _ in range(20):
            r = self.client.post(url, {})  # form inválido: barato, sem Maximo
            self.assertNotEqual(r.status_code, 429)
        self.assertEqual(self.client.post(url, {}).status_code, 429)

    def test_flood_editar_interacao(self):
        # id inexistente: o throttle conta o POST antes do get_object_or_404 (404).
        url = reverse("tickets:editar_interacao", args=[999999])
        for _ in range(20):
            r = self.client.post(url)
            self.assertNotEqual(r.status_code, 429)
        self.assertEqual(self.client.post(url).status_code, 429)

    def test_flood_marcar_todas_lidas(self):
        url = reverse("tickets:marcar_todas_notificacoes_lidas")
        for _ in range(20):
            r = self.client.post(url)
            self.assertNotEqual(r.status_code, 429)
        self.assertEqual(self.client.post(url).status_code, 429)


@override_settings(RATELIMIT_ENABLE=True)
class RateLimitGetTests(TestCase):
    """Rate limit nos endpoints GET: downloads (banda) e filtros (carga DB)."""

    def setUp(self):
        cache.clear()
        self.client = Client()
        self.user = Cliente.objects.create_user(
            email="rlg@teste.com", username="rlg", password="x", location="CORP"
        )
        self.user.precisa_trocar_senha = False
        self.user.save()
        self.client.force_login(self.user)

    def test_flood_download_interacao(self):
        # id inexistente: throttle conta o GET antes do 404.
        url = reverse("tickets:download_anexo", args=[999999])
        for _ in range(40):
            r = self.client.get(url)
            self.assertNotEqual(r.status_code, 429)
        self.assertEqual(self.client.get(url).status_code, 429)

    def test_flood_download_multiplo(self):
        url = reverse(
            "tickets:download_anexo_multiplo",
            args=["00000000-0000-0000-0000-000000000000"],
        )
        for _ in range(40):
            r = self.client.get(url)
            self.assertNotEqual(r.status_code, 429)
        self.assertEqual(self.client.get(url).status_code, 429)

    def test_flood_fila_atendimento(self):
        url = reverse("tickets:fila_atendimento")
        for _ in range(30):
            r = self.client.get(url)  # 200 ou redirect; nunca 429 até o teto
            self.assertNotEqual(r.status_code, 429)
        self.assertEqual(self.client.get(url).status_code, 429)

    def test_flood_meus_tickets(self):
        url = reverse("tickets:meus_tickets")
        for _ in range(30):
            r = self.client.get(url)
            self.assertNotEqual(r.status_code, 429)
        self.assertEqual(self.client.get(url).status_code, 429)


@override_settings(RATELIMIT_ENABLE=True)
class GlobalThrottleTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        self.user = Cliente.objects.create_user(
            email="gt@teste.com", username="gt", password="x"
        )
        self.user.precisa_trocar_senha = False
        self.user.save()

    @patch("tickets.middleware.RATE_GLOBAL", "3/m")
    def test_rede_global_bloqueia_acima_do_teto(self):
        self.client.force_login(self.user)
        url = reverse("tickets:notificacoes_badge")  # endpoint leve, não decorado
        for _ in range(3):
            self.assertNotEqual(self.client.get(url).status_code, 429)
        self.assertEqual(self.client.get(url).status_code, 429)

    @patch("tickets.middleware.RATE_GLOBAL", "3/m")
    def test_anonimo_nao_e_limitado_pela_rede_global(self):
        # sem login: a rede global pula (login_view/axes cuidam do anônimo).
        url = reverse("tickets:login")
        for _ in range(6):
            self.assertNotEqual(self.client.get(url).status_code, 429)

    def test_pular_ignora_logs_e_anonimo(self):
        from tickets.middleware import GlobalThrottleMiddleware
        mw = GlobalThrottleMiddleware(lambda req: HttpResponse("ok"))
        factory = RequestFactory()

        req_logs = factory.get("/logs/stream/"); req_logs.user = self.user
        self.assertTrue(mw._pular(req_logs))

        from django.contrib.auth.models import AnonymousUser
        req_anon = factory.get("/qualquer"); req_anon.user = AnonymousUser()
        self.assertTrue(mw._pular(req_anon))

        req_ok = factory.get("/meus-tickets/"); req_ok.user = self.user
        self.assertFalse(mw._pular(req_ok))


class AutoInscricaoColegaViewTest(TestCase):
    """Colega da mesma empresa que posta no chat vira colega_notificado.
    Solicitante e consultor/owner NÃO entram (já são notificados por outra via)."""

    def setUp(self):
        self.client = Client()
        self.g_cons = Group.objects.create(name="Consultores")
        self.amb = Ambiente.objects.create(nome_ambiente="Prod", numero_ativo="A1")
        self.dono = Cliente.objects.create_user(
            username="dono", email="dono@empresa.com", password="x", location="PAMPA"
        )
        self.colega = Cliente.objects.create_user(
            username="colega", email="colega@empresa.com", password="x", location="PAMPA"
        )
        self.consultor = Cliente.objects.create_user(
            username="cons", email="c@empresa.com", password="x",
            location="PAMPA", person_id="P01",
        )
        self.consultor.groups.add(self.g_cons)
        self.ticket = Ticket.objects.create(
            cliente=self.dono, ambiente=self.amb, sumario="s", descricao="d",
            prioridade="3", status_maximo="INPROG", maximo_id="SR1", owner="P01",
        )
        cache.clear()

    def _post(self, msg):
        url = reverse("tickets:detalhe_ticket", kwargs={"pk": self.ticket.pk})
        with patch("tickets.views.MaximoSenderService.enviar_interacao", return_value=True), \
             patch("tickets.views.NotificationService.notificar_nova_interacao"):
            return self.client.post(url, {"mensagem": msg})

    def test_colega_que_posta_vira_notificado(self):
        self.client.force_login(self.colega)
        self._post("ajuda")
        self.assertIn(self.colega, self.ticket.colegas_notificados.all())

    def test_solicitante_que_posta_nao_entra(self):
        self.client.force_login(self.dono)
        self._post("minha msg")
        self.assertNotIn(self.dono, self.ticket.colegas_notificados.all())

    def test_consultor_owner_que_posta_nao_entra(self):
        self.client.force_login(self.consultor)
        self._post("resposta")
        self.assertNotIn(self.consultor, self.ticket.colegas_notificados.all())

    def test_segundo_post_do_colega_nao_duplica(self):
        self.client.force_login(self.colega)
        self._post("um")
        self._post("dois")
        self.assertEqual(
            self.ticket.colegas_notificados.filter(pk=self.colega.pk).count(), 1
        )


class BackfillColegasInteragentesTest(TestCase):
    """Backfill: autores de interações que sejam colegas elegíveis viram
    colegas_notificados. Inelegíveis (outra empresa, consultor, gmail cruzado)
    ficam de fora. Idempotente."""

    def setUp(self):
        self.g_cons = Group.objects.create(name="Consultores")
        self.amb = Ambiente.objects.create(nome_ambiente="Prod", numero_ativo="A1")
        self.dono = Cliente.objects.create_user(
            username="dono", email="dono@empresa.com", password="x", location="PAMPA"
        )
        self.ticket = Ticket.objects.create(
            cliente=self.dono, ambiente=self.amb, sumario="s", descricao="d", prioridade="3"
        )
        self.colega = Cliente.objects.create_user(
            username="colega", email="colega@empresa.com", password="x", location="PAMPA"
        )
        self.intruso = Cliente.objects.create_user(
            username="intruso", email="i@abl.com", password="x", location="ABL"
        )
        self.consultor = Cliente.objects.create_user(
            username="cons", email="c@empresa.com", password="x", location="PAMPA"
        )
        self.consultor.groups.add(self.g_cons)
        self.gmail = Cliente.objects.create_user(
            username="gm", email="alguem@gmail.com", password="x", location="PAMPA"
        )
        # Histórico de interações no ticket (autores variados)
        for autor in (self.colega, self.intruso, self.consultor, self.gmail):
            TicketInteracao.objects.create(ticket=self.ticket, autor=autor, mensagem="oi")

    def test_backfill_inscreve_so_colega_elegivel(self):
        from tickets.backfill import inscrever_colegas_interagentes
        inscrever_colegas_interagentes(django_apps)
        notificados = set(self.ticket.colegas_notificados.all())
        self.assertIn(self.colega, notificados)
        self.assertNotIn(self.intruso, notificados)      # outra empresa
        self.assertNotIn(self.consultor, notificados)    # grupo Consultores
        self.assertNotIn(self.gmail, notificados)        # mundo de e-mail cruzado
        self.assertNotIn(self.dono, notificados)         # solicitante

    def test_backfill_idempotente(self):
        from tickets.backfill import inscrever_colegas_interagentes
        inscrever_colegas_interagentes(django_apps)
        inscrever_colegas_interagentes(django_apps)
        self.assertEqual(
            self.ticket.colegas_notificados.filter(pk=self.colega.pk).count(), 1
        )

    def test_backfill_location_vazia_ignora(self):
        from tickets.backfill import inscrever_colegas_interagentes
        self.dono.location = ""
        self.dono.save()
        inscrever_colegas_interagentes(django_apps)
        self.assertEqual(self.ticket.colegas_notificados.count(), 0)


class ReenviarNotificacoesEmailTests(TestCase):
    """Reenvio de notificações cujo e-mail morreu na falha de SMTP (535)."""

    def setUp(self):
        self.user = Cliente.objects.create(
            email="dono@reenvio.com", username="dono_reenvio", first_name="Ana"
        )
        self.ticket = Ticket.objects.create(
            cliente=self.user, sumario="Impressora parada", descricao="d",
            status_maximo="INPROG", maximo_id="SR-500",
        )
        mail.outbox = []

    def _notificacao(self, *, quando, tipo="status", mensagem="O chamado agora está: Em Andamento"):
        n = Notificacao.objects.create(
            destinatario=self.user, ticket=self.ticket, titulo="Status Atualizado",
            tipo=tipo, mensagem=mensagem, link=f"/tickets/{self.ticket.pk}/",
        )
        # data_criacao é auto_now_add; sobrescreve para posicionar na janela
        Notificacao.objects.filter(pk=n.pk).update(data_criacao=quando)
        return n

    def _run(self, *args):
        out = StringIO()
        call_command("reenviar_notificacoes_email", *args, stdout=out)
        return out.getvalue()

    def test_dry_run_e_padrao_nao_envia(self):
        self._notificacao(quando=timezone.now() - timedelta(hours=1))
        saida = self._run("--desde", (timezone.now() - timedelta(hours=2)).isoformat(),
                          "--ate", timezone.now().isoformat())
        self.assertEqual(len(mail.outbox), 0)
        self.assertIn("dono@reenvio.com", saida)

    def test_enviar_manda_email_por_notificacao(self):
        self._notificacao(quando=timezone.now() - timedelta(hours=1))
        self._run("--desde", (timezone.now() - timedelta(hours=2)).isoformat(),
                  "--ate", timezone.now().isoformat(), "--enviar")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["dono@reenvio.com"])

    def test_ignora_notificacao_fora_da_janela(self):
        self._notificacao(quando=timezone.now() - timedelta(days=5))
        self._run("--desde", (timezone.now() - timedelta(hours=2)).isoformat(),
                  "--ate", timezone.now().isoformat(), "--enviar")
        self.assertEqual(len(mail.outbox), 0)

    def test_usa_status_congelado_nao_o_atual_do_ticket(self):
        # Notificação diz "Em Andamento"; o ticket já mudou para CLOSED desde
        # então. O reenvio deve refletir o fato do momento, não o estado atual.
        self._notificacao(quando=timezone.now() - timedelta(hours=1),
                          mensagem="O chamado agora está: Em Andamento")
        # .update() evita o signal de status (que dispararia e-mail e sujaria o outbox)
        Ticket.objects.filter(pk=self.ticket.pk).update(status_maximo="CLOSED")
        mail.outbox = []
        self._run("--desde", (timezone.now() - timedelta(hours=2)).isoformat(),
                  "--ate", timezone.now().isoformat(), "--enviar")
        corpo = mail.outbox[0].body
        self.assertIn("Em Andamento", corpo)
        self.assertNotIn("Fechado", corpo)

    def test_corpo_avisa_que_e_reenvio_atrasado(self):
        self._notificacao(quando=timezone.now() - timedelta(hours=1))
        self._run("--desde", (timezone.now() - timedelta(hours=2)).isoformat(),
                  "--ate", timezone.now().isoformat(), "--enviar")
        self.assertIn("atraso", mail.outbox[0].body.lower())

    def test_link_absoluto_no_corpo(self):
        self._notificacao(quando=timezone.now() - timedelta(hours=1))
        self._run("--desde", (timezone.now() - timedelta(hours=2)).isoformat(),
                  "--ate", timezone.now().isoformat(), "--enviar")
        self.assertIn(f"/tickets/{self.ticket.pk}/", mail.outbox[0].body)


class ReenviarFiltroParaTests(TestCase):
    """--para isola um destinatário quando a janela pega vários (mesmo bulk_create)."""

    def setUp(self):
        self.ana = Cliente.objects.create(email="ana@f.com", username="ana_f", first_name="Ana")
        self.bob = Cliente.objects.create(email="bob@f.com", username="bob_f", first_name="Bob")
        self.ticket = Ticket.objects.create(
            cliente=self.ana, sumario="S", descricao="d", status_maximo="INPROG", maximo_id="SR-9"
        )
        quando = timezone.now() - timedelta(hours=1)
        for dest in (self.ana, self.bob):
            n = Notificacao.objects.create(
                destinatario=dest, ticket=self.ticket, titulo="Nova Mensagem",
                tipo="mensagem", mensagem="x: y", link=f"/tickets/{self.ticket.pk}/",
            )
            Notificacao.objects.filter(pk=n.pk).update(data_criacao=quando)
        mail.outbox = []

    def _run(self, *args):
        out = StringIO()
        call_command("reenviar_notificacoes_email", *args, stdout=out)
        return out.getvalue()

    def _janela(self):
        return ("--desde", (timezone.now() - timedelta(hours=2)).isoformat(),
                "--ate", timezone.now().isoformat())

    def test_para_envia_so_ao_destinatario_indicado(self):
        self._run(*self._janela(), "--para", "bob@f.com", "--enviar")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["bob@f.com"])

    def test_sem_para_envia_a_todos(self):
        self._run(*self._janela(), "--enviar")
        self.assertEqual(len(mail.outbox), 2)

    def test_para_e_case_insensitive(self):
        self._run(*self._janela(), "--para", "BOB@F.COM", "--enviar")
        self.assertEqual(len(mail.outbox), 1)

    def test_para_no_dry_run_lista_so_o_indicado(self):
        saida = self._run(*self._janela(), "--para", "bob@f.com")
        self.assertIn("bob@f.com", saida)
        self.assertNotIn("ana@f.com", saida)
        self.assertEqual(len(mail.outbox), 0)


class EmailPendenteModelTest(TestCase):
    def test_defaults_de_uma_linha_nova(self):
        p = EmailPendente.objects.create(
            destinatario="a@x.com", assunto="A", corpo_html="<p>c</p>"
        )
        self.assertEqual(p.tentativas, 0)
        self.assertEqual(p.ultimo_erro, "")
        self.assertIsNone(p.ultima_tentativa_em)
        self.assertFalse(p.desistiu)
        self.assertIsNotNone(p.criado_em)

    def test_ordering_mais_antigo_primeiro(self):
        nova = EmailPendente.objects.create(
            destinatario="nova@x.com", assunto="A", corpo_html="<p>c</p>"
        )
        antiga = EmailPendente.objects.create(
            destinatario="antiga@x.com", assunto="A", corpo_html="<p>c</p>"
        )
        EmailPendente.objects.filter(pk=antiga.pk).update(
            criado_em=timezone.now() - timedelta(hours=5)
        )
        self.assertEqual(
            list(EmailPendente.objects.values_list("destinatario", flat=True)),
            ["antiga@x.com", "nova@x.com"],
        )


class CapturaEmailPendenteTest(TestCase):
    def setUp(self):
        mail.outbox = []

    @patch("tickets.services.EmailMessage.send", side_effect=Exception("(535, b'Incorrect authentication data')"))
    def test_falha_grava_pendente_com_email_renderizado(self, _mock_send):
        NotificationService._enviar_email_generico(
            ["a@x.com"], "Assunto X", "<p>corpo renderizado</p>"
        )
        p = EmailPendente.objects.get()
        self.assertEqual(p.destinatario, "a@x.com")
        self.assertEqual(p.assunto, "Assunto X")
        self.assertEqual(p.corpo_html, "<p>corpo renderizado</p>")
        self.assertEqual(p.tentativas, 1)
        self.assertIn("535", p.ultimo_erro)
        self.assertIsNotNone(p.ultima_tentativa_em)
        self.assertFalse(p.desistiu)

    @patch("tickets.services.EmailMessage.send", side_effect=Exception("boom"))
    def test_falha_grava_uma_linha_por_destinatario(self, _mock_send):
        NotificationService._enviar_email_generico(
            ["a@x.com", "b@x.com"], "A", "<p>c</p>"
        )
        self.assertEqual(
            sorted(EmailPendente.objects.values_list("destinatario", flat=True)),
            ["a@x.com", "b@x.com"],
        )

    def test_sucesso_nao_grava_pendente(self):
        NotificationService._enviar_email_generico(["a@x.com"], "A", "<p>c</p>")
        self.assertEqual(EmailPendente.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 1)

    def test_lista_vazia_nao_grava_nada(self):
        NotificationService._enviar_email_generico([], "A", "<p>c</p>")
        self.assertEqual(EmailPendente.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)


class ReprocessarEmailsPendentesTest(TestCase):
    def setUp(self):
        mail.outbox = []

    def _pendente(self, destinatario="a@x.com", **kwargs):
        return EmailPendente.objects.create(
            destinatario=destinatario, assunto="Assunto X",
            corpo_html="<p>corpo</p>", **kwargs
        )

    def _run(self):
        out = StringIO()
        call_command("reprocessar_emails_pendentes", stdout=out)
        return out.getvalue()

    def test_envia_pendente_e_apaga_a_linha(self):
        self._pendente("a@x.com")
        self._run()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["a@x.com"])
        self.assertEqual(mail.outbox[0].from_email, settings.DEFAULT_FROM_EMAIL)
        self.assertEqual(mail.outbox[0].subject, "Assunto X")
        self.assertEqual(mail.outbox[0].body, "<p>corpo</p>")
        self.assertEqual(EmailPendente.objects.count(), 0)

    def test_email_reenviado_e_html(self):
        self._pendente()
        self._run()
        self.assertEqual(mail.outbox[0].content_subtype, "html")

    @patch("tickets.management.commands.reprocessar_emails_pendentes.EmailMessage.send",
           side_effect=Exception("[Errno 111] Connection refused"))
    def test_falha_incrementa_tentativas_e_mantem_a_linha(self, _mock_send):
        p = self._pendente(tentativas=1)
        self._run()
        p.refresh_from_db()
        self.assertEqual(p.tentativas, 2)
        self.assertIn("Connection refused", p.ultimo_erro)
        self.assertIsNotNone(p.ultima_tentativa_em)
        self.assertFalse(p.desistiu)
        self.assertEqual(EmailPendente.objects.count(), 1)

    def test_sem_pendentes_nao_faz_nada(self):
        self._run()
        self.assertEqual(len(mail.outbox), 0)

    def test_erro_no_delete_nao_vira_falha_de_envio(self):
        p = self._pendente(tentativas=1)
        with patch.object(EmailPendente, "delete", side_effect=Exception("db caiu")):
            with self.assertRaises(Exception):
                self._run()
        p.refresh_from_db()
        self.assertEqual(p.tentativas, 1)
        self.assertEqual(p.ultimo_erro, "")
        self.assertEqual(len(mail.outbox), 1)

    def _envelhecer(self, pendente, horas):
        EmailPendente.objects.filter(pk=pendente.pk).update(
            criado_em=timezone.now() - timedelta(hours=horas)
        )

    def test_linha_com_mais_de_72h_desiste_sem_tentar_enviar(self):
        p = self._pendente()
        self._envelhecer(p, 73)
        self._run()
        p.refresh_from_db()
        self.assertTrue(p.desistiu)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(p.tentativas, 0)

    def test_linha_com_menos_de_72h_ainda_e_enviada(self):
        p = self._pendente()
        self._envelhecer(p, 71)
        self._run()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(EmailPendente.objects.count(), 0)

    def test_linha_que_desistiu_e_ignorada_nos_ticks_seguintes(self):
        self._pendente(desistiu=True)
        self._run()
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(EmailPendente.objects.count(), 1)

    def test_teto_de_50_por_execucao(self):
        for i in range(51):
            self._pendente(f"u{i}@x.com")
        self._run()
        self.assertEqual(len(mail.outbox), 50)
        self.assertEqual(EmailPendente.objects.count(), 1)

    def test_abre_uma_conexao_smtp_para_o_lote_inteiro(self):
        for i in range(3):
            self._pendente(f"u{i}@x.com")
        conexao = mail.get_connection(
            backend="django.core.mail.backends.locmem.EmailBackend"
        )
        with patch(
            "tickets.management.commands.reprocessar_emails_pendentes.get_connection",
            return_value=conexao,
        ):
            with patch.object(conexao, "open", return_value=True) as mock_open:
                self._run()
        self.assertEqual(mock_open.call_count, 1)
        self.assertEqual(len(mail.outbox), 3)

    def test_smtp_fora_do_ar_nao_toca_nas_linhas(self):
        p = self._pendente(tentativas=1)
        conexao = mail.get_connection(
            backend="django.core.mail.backends.locmem.EmailBackend"
        )
        with patch(
            "tickets.management.commands.reprocessar_emails_pendentes.get_connection",
            return_value=conexao,
        ):
            with patch.object(
                conexao, "open", side_effect=Exception("[Errno 111] Connection refused")
            ):
                self._run()
        p.refresh_from_db()
        self.assertEqual(p.tentativas, 1)
        self.assertFalse(p.desistiu)
        self.assertEqual(len(mail.outbox), 0)


from django.core.management.base import CommandError


class ModoManutencaoModelTest(TestCase):
    """Singleton: sempre pk=1, uma linha só."""

    def test_get_solo_cria_desligado(self):
        modo = ModoManutencao.get_solo()
        self.assertEqual(modo.pk, 1)
        self.assertFalse(modo.ativo)

    def test_get_solo_nao_duplica(self):
        ModoManutencao.get_solo()
        ModoManutencao.get_solo()
        self.assertEqual(ModoManutencao.objects.count(), 1)

    def test_save_sempre_na_pk_1(self):
        outro = ModoManutencao(ativo=True)
        outro.save()
        self.assertEqual(outro.pk, 1)
        self.assertEqual(ModoManutencao.objects.count(), 1)

    def test_delete_bloqueado(self):
        modo = ModoManutencao.get_solo()
        with self.assertRaises(NotImplementedError):
            modo.delete()

    def test_esta_ativo_reflete_estado(self):
        self.assertFalse(ModoManutencao.esta_ativo())
        ModoManutencao.get_solo().ligar()
        self.assertTrue(ModoManutencao.esta_ativo())

    def test_ligar_carimba_quem_e_quando(self):
        user = Cliente.objects.create_user(
            email="adm@itconsol.com", username="adm", password="123"
        )
        ModoManutencao.get_solo().ligar(mensagem="Janela do banco", por=user)
        modo = ModoManutencao.get_solo()
        self.assertTrue(modo.ativo)
        self.assertEqual(modo.mensagem, "Janela do banco")
        self.assertEqual(modo.ativado_por, user)
        self.assertIsNotNone(modo.ativado_em)

    def test_ligar_sem_mensagem_usa_padrao(self):
        ModoManutencao.get_solo().ligar()
        self.assertEqual(
            ModoManutencao.get_solo().mensagem, ModoManutencao.MENSAGEM_PADRAO
        )

    def test_desligar_limpa_previsao(self):
        modo = ModoManutencao.get_solo()
        modo.ligar(previsao=timezone.now())
        modo.desligar()
        modo = ModoManutencao.get_solo()
        self.assertFalse(modo.ativo)
        self.assertIsNone(modo.previsao_retorno)


class ModoManutencaoBannerTest(TestCase):
    """Aviso aparece para logado e para anônimo (tela de login)."""

    def setUp(self):
        self.client = Client()
        self.user = Cliente.objects.create_user(
            email="user@acme.com", username="user", password="123", location="ACME",
        )
        self.user.precisa_trocar_senha = False
        self.user.save()

    def test_sem_manutencao_nao_mostra_aviso(self):
        self.client.force_login(self.user)
        resp = self.client.get(reverse("tickets:pagina_inicial"))
        self.assertNotContains(resp, "Portal em manutenção")

    def test_com_manutencao_mostra_aviso_para_logado(self):
        ModoManutencao.get_solo().ligar(mensagem="Janela do banco")
        self.client.force_login(self.user)
        resp = self.client.get(reverse("tickets:pagina_inicial"))
        self.assertContains(resp, "Portal em manutenção")
        self.assertContains(resp, "Janela do banco")

    def test_com_manutencao_mostra_aviso_no_login(self):
        ModoManutencao.get_solo().ligar(mensagem="Janela do banco")
        resp = self.client.get(reverse("tickets:login"))
        self.assertContains(resp, "Portal em manutenção")

    def test_banner_do_login_fica_fora_do_container(self):
        # O login transforma `body > .container` em flex centralizado: banner
        # dentro dele empurra o card de login para o lado.
        ModoManutencao.get_solo().ligar()
        corpo = self.client.get(reverse("tickets:login")).content.decode()
        self.assertLess(
            corpo.index("Portal em manutenção"),
            corpo.index('<div class="container mt-4">'),
        )

    def test_contexto_expoe_none_quando_desligado(self):
        self.client.force_login(self.user)
        resp = self.client.get(reverse("tickets:pagina_inicial"))
        self.assertIsNone(resp.context["manutencao"])


class ModoManutencaoCriarTicketTest(TestCase):
    """Criação de ticket bloqueada em GET e POST durante a manutenção."""

    def setUp(self):
        self.client = Client()
        self.user = Cliente.objects.create_user(
            email="abre@acme.com", username="abre", password="123",
            location="ACME", person_id="P01",
        )
        self.user.precisa_trocar_senha = False
        self.user.save()
        self.ambiente = Ambiente.objects.create(nome_ambiente="ERP", numero_ativo="009")
        self.ambiente.clientes.add(self.user)
        self.client.force_login(self.user)

    def _post_valido(self):
        data = {
            "sumario": "Erro no ERP",
            "descricao": "Trava ao salvar",
            "prioridade": "2",
            "ambiente": self.ambiente.id,
            "documento_requisicao": SimpleUploadedFile(
                "req.docx", b"PK\x03\x04docxbytes",
                content_type=(
                    "application/vnd.openxmlformats-officedocument"
                    ".wordprocessingml.document"
                ),
            ),
        }
        return self.client.post(reverse("tickets:criar_ticket"), data)

    def test_get_esconde_form_e_mostra_aviso(self):
        ModoManutencao.get_solo().ligar(mensagem="Janela do banco")
        resp = self.client.get(reverse("tickets:criar_ticket"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "temporariamente indisponível")
        self.assertNotContains(resp, 'id="ticketForm"')

    @patch("tickets.views.MaximoEmailService.enviar_ticket_maximo")
    @patch("tickets.views.MaximoSenderService.criar_sr")
    def test_post_nao_cria_ticket(self, mock_criar, mock_email):
        ModoManutencao.get_solo().ligar()
        resp = self._post_valido()
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Ticket.objects.exists())
        mock_criar.assert_not_called()
        mock_email.assert_not_called()

    @patch("tickets.views.MaximoEmailService.enviar_ticket_maximo")
    @patch("tickets.views.MaximoSenderService.criar_sr")
    def test_desligado_volta_a_criar(self, mock_criar, mock_email):
        mock_criar.return_value = {"ticketid": "2277", "href": "https://mx/_ABC--"}
        modo = ModoManutencao.get_solo()
        modo.ligar()
        modo.desligar()
        resp = self._post_valido()
        self.assertRedirects(resp, reverse("tickets:ticket_sucesso"))
        self.assertTrue(Ticket.objects.filter(sumario="Erro no ERP").exists())

    def test_botao_novo_ticket_desabilitado_na_home(self):
        ModoManutencao.get_solo().ligar()
        resp = self.client.get(reverse("tickets:pagina_inicial"))
        url_criar = reverse("tickets:criar_ticket")
        self.assertNotContains(resp, f'href="{url_criar}"')

class ModoManutencaoSuperuserTest(TestCase):
    """Durante a manutenção só o superusuário continua abrindo ticket."""

    def setUp(self):
        self.client = Client()
        self.admin = Cliente.objects.create_superuser(
            email="admin@itconsol.com", username="admin", password="123",
            location="ITC", person_id="P99",
        )
        self.admin.precisa_trocar_senha = False
        self.admin.save()
        self.ambiente = Ambiente.objects.create(nome_ambiente="ERP", numero_ativo="009")
        self.ambiente.clientes.add(self.admin)
        self.client.force_login(self.admin)
        ModoManutencao.get_solo().ligar(mensagem="Janela do banco")

    def _post_valido(self):
        data = {
            "sumario": "Teste na janela",
            "descricao": "Validando o portal",
            "prioridade": "2",
            "ambiente": self.ambiente.id,
            "documento_requisicao": SimpleUploadedFile(
                "req.docx", b"PKdocxbytes",
                content_type=(
                    "application/vnd.openxmlformats-officedocument"
                    ".wordprocessingml.document"
                ),
            ),
        }
        return self.client.post(reverse("tickets:criar_ticket"), data)

    def test_get_mostra_form_com_aviso(self):
        resp = self.client.get(reverse("tickets:criar_ticket"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'id="ticketForm"')
        self.assertContains(resp, "liberada apenas para administradores")
        self.assertNotContains(resp, "Abertura de tickets temporariamente indispon")

    @patch("tickets.views.MaximoEmailService.enviar_ticket_maximo")
    @patch("tickets.views.MaximoSenderService.criar_sr")
    def test_post_cria_ticket(self, mock_criar, mock_email):
        mock_criar.return_value = {"ticketid": "2277", "href": "https://mx/_ABC--"}
        resp = self._post_valido()
        self.assertRedirects(resp, reverse("tickets:ticket_sucesso"))
        self.assertTrue(Ticket.objects.filter(sumario="Teste na janela").exists())

    def test_botao_novo_ticket_continua_ativo_na_home(self):
        resp = self.client.get(reverse("tickets:pagina_inicial"))
        self.assertContains(resp, f'href="{reverse("tickets:criar_ticket")}"')

    def test_banner_continua_visivel_para_o_admin(self):
        resp = self.client.get(reverse("tickets:pagina_inicial"))
        self.assertContains(resp, "Portal em manuten")

    def test_consultor_is_staff_continua_bloqueado(self):
        consultor = Cliente.objects.create_user(
            email="cons@itconsol.com", username="cons", password="123",
            location="ITC", person_id="P98", is_staff=True,
        )
        consultor.precisa_trocar_senha = False
        consultor.save()
        self.client.force_login(consultor)
        resp = self.client.get(reverse("tickets:criar_ticket"))
        self.assertContains(resp, "temporariamente indispon")
        self.assertNotContains(resp, 'id="ticketForm"')



class ModoManutencaoCommandsTest(TestCase):
    """Comandos de cron abortam com a manutenção ligada."""

    def _run(self, nome, **kwargs):
        out = StringIO()
        call_command(nome, stdout=out, **kwargs)
        return out.getvalue()

    @patch("tickets.management.commands.sincronizar_maximo.Command.handle")
    def test_comando_nao_roda_com_manutencao(self, mock_handle):
        ModoManutencao.get_solo().ligar()
        saida = self._run("sincronizar_maximo")
        mock_handle.assert_not_called()
        self.assertIn("Modo de manutenção ativo", saida)

    @patch("tickets.management.commands.sincronizar_maximo.Command.handle", return_value=None)
    def test_comando_roda_sem_manutencao(self, mock_handle):
        self._run("sincronizar_maximo")
        mock_handle.assert_called_once()

    @patch("tickets.management.commands.sincronizar_maximo.Command.handle", return_value=None)
    def test_flag_ignorar_forca_execucao(self, mock_handle):
        ModoManutencao.get_solo().ligar()
        self._run("sincronizar_maximo", ignorar_manutencao=True)
        mock_handle.assert_called_once()

    def test_reprocessar_emails_nao_envia_com_manutencao(self):
        EmailPendente.objects.create(
            destinatario="a@b.com", assunto="Assunto", corpo_html="<p>x</p>",
        )
        ModoManutencao.get_solo().ligar()
        self._run("reprocessar_emails_pendentes")
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(EmailPendente.objects.count(), 1)


class ModoManutencaoCommandControleTest(TestCase):
    """O comando modo_manutencao roda mesmo com a manutenção ligada."""

    def _run(self, *args, **kwargs):
        out = StringIO()
        call_command("modo_manutencao", *args, stdout=out, **kwargs)
        return out.getvalue()

    def test_ligar(self):
        saida = self._run("ligar", "--mensagem", "Janela do banco")
        self.assertTrue(ModoManutencao.esta_ativo())
        self.assertEqual(ModoManutencao.get_solo().mensagem, "Janela do banco")
        self.assertIn("LIGADO", saida)

    def test_desligar_funciona_com_modo_ligado(self):
        ModoManutencao.get_solo().ligar()
        saida = self._run("desligar")
        self.assertFalse(ModoManutencao.esta_ativo())
        self.assertIn("DESLIGADO", saida)

    def test_status_nao_altera_estado(self):
        saida = self._run("status")
        self.assertIn("desligado", saida)
        self.assertFalse(ModoManutencao.esta_ativo())

    def test_ligar_com_previsao_e_autor(self):
        user = Cliente.objects.create_user(
            email="adm@itconsol.com", username="adm", password="123"
        )
        self._run("ligar", "--previsao", "2026-08-13T22:00", "--por", "adm")
        modo = ModoManutencao.get_solo()
        self.assertEqual(modo.ativado_por, user)
        self.assertIsNotNone(modo.previsao_retorno)
        self.assertFalse(timezone.is_naive(modo.previsao_retorno))

    def test_previsao_invalida_falha(self):
        with self.assertRaises(CommandError):
            self._run("ligar", "--previsao", "ontem")

    def test_usuario_inexistente_falha(self):
        with self.assertRaises(CommandError):
            self._run("ligar", "--por", "ninguem")


class TemplateSemComentarioVazadoTest(TestCase):
    """Regressão: {# #} do Django é de UMA linha só.

    Comentário quebrado em duas linhas não casa com o lexer e o resto vaza
    como texto na página (aconteceu no banner de manutenção: empurrou o card
    de login para o lado e imprimiu '... #}' na tela).
    """

    def setUp(self):
        self.client = Client()
        self.user = Cliente.objects.create_user(
            email="tpl@acme.com", username="tpl", password="123", location="ACME",
        )
        self.user.precisa_trocar_senha = False
        self.user.save()

    def _sem_vazamento(self, resp):
        corpo = resp.content.decode()
        self.assertNotIn("#}", corpo)
        self.assertNotIn("{#", corpo)

    def test_login_sem_manutencao(self):
        self._sem_vazamento(self.client.get(reverse("tickets:login")))

    def test_login_com_manutencao(self):
        ModoManutencao.get_solo().ligar()
        self._sem_vazamento(self.client.get(reverse("tickets:login")))

    def test_home_com_manutencao(self):
        ModoManutencao.get_solo().ligar()
        self.client.force_login(self.user)
        self._sem_vazamento(self.client.get(reverse("tickets:pagina_inicial")))

    def test_criar_ticket_com_manutencao(self):
        ModoManutencao.get_solo().ligar()
        self.client.force_login(self.user)
        self._sem_vazamento(self.client.get(reverse("tickets:criar_ticket")))

    def test_meus_tickets_com_manutencao(self):
        ModoManutencao.get_solo().ligar()
        self.client.force_login(self.user)
        self._sem_vazamento(self.client.get(reverse("tickets:meus_tickets")))


CONSULTA_SR = (
    "tickets.management.commands.recriar_sr_maximo.Command._consultar_sr"
)


class RecriarSrMaximoCommandTest(TestCase):
    """Recriação da SR no Maximo (restore apagou as SRs pós-13/08)."""

    def setUp(self):
        self.user = Cliente.objects.create_user(
            email="dono@acme.com", username="dono", password="123",
            location="ACME", person_id="P42",
        )
        self.ambiente = Ambiente.objects.create(nome_ambiente="ERP", numero_ativo="009")
        self.ticket = Ticket.objects.create(
            cliente=self.user, sumario="Sistema inoperante",
            descricao="Conforme print", prioridade="1",
            ambiente=self.ambiente, maximo_id="9001",
        )

    def _run(self, *args):
        out = StringIO()
        call_command("recriar_sr_maximo", self.ticket.id, *args, stdout=out)
        return out.getvalue()

    @patch(CONSULTA_SR, return_value=None)
    @patch("tickets.services.MaximoSenderService.criar_sr")
    def test_recria_e_regrava_maximo_id(self, mock_criar, mock_href):
        mock_criar.return_value = {"ticketid": "12345", "href": "https://mx/_ABC--"}
        saida = self._run()
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.maximo_id, "12345")
        self.assertIn("9001 -> 12345", saida)
        # Solicitante da SR nova continua o dono do ticket, não quem rodou.
        self.assertEqual(mock_criar.call_args[0][1], self.user)

    @patch(CONSULTA_SR, return_value={"ticketid": "9001", "description": "Sistema inoperante", "status": "NEW"})
    @patch("tickets.services.MaximoSenderService.criar_sr")
    def test_pula_quando_sr_ainda_existe(self, mock_criar, mock_href):
        saida = self._run()
        mock_criar.assert_not_called()
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.maximo_id, "9001")
        self.assertIn("existe no Maximo", saida)
        # Mostra a descrição da SR encontrada: depois do restore o número pode
        # ter sido reaproveitado por outra SR.
        self.assertIn("Sistema inoperante", saida)
        self.assertIn("--forcar", saida)

    @patch(CONSULTA_SR, return_value={"ticketid": "9001", "description": "Sistema inoperante", "status": "NEW"})
    @patch("tickets.services.MaximoSenderService.criar_sr")
    def test_forcar_recria_mesmo_com_sr_existente(self, mock_criar, mock_href):
        mock_criar.return_value = {"ticketid": "12345", "href": "https://mx/_ABC--"}
        self._run("--forcar")
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.maximo_id, "12345")

    @patch(CONSULTA_SR, return_value=None)
    @patch("tickets.services.MaximoSenderService.criar_sr")
    def test_dry_run_nao_envia_nem_salva(self, mock_criar, mock_href):
        saida = self._run("--dry-run")
        mock_criar.assert_not_called()
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.maximo_id, "9001")
        self.assertIn("DRY-RUN", saida)

    @patch(CONSULTA_SR, return_value=None)
    @patch("tickets.services.MaximoSenderService.criar_sr", return_value=None)
    def test_falha_na_criacao_mantem_maximo_id(self, mock_criar, mock_href):
        saida = self._run()
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.maximo_id, "9001")
        self.assertIn("FALHA", saida)

    @patch("tickets.services.MaximoSenderService.enviar_anexos", return_value=True)
    @patch("tickets.services.MaximoSenderService.enviar_anexos_criacao", return_value=True)
    @patch("tickets.services.MaximoSenderService.enviar_interacao", return_value=True)
    @patch(CONSULTA_SR, return_value=None)
    @patch("tickets.services.MaximoSenderService.criar_sr")
    def test_reenvia_anexos_e_worklogs(
        self, mock_criar, mock_href, mock_wl, mock_anexos_criacao, mock_anexos_chat
    ):
        mock_criar.return_value = {
            "ticketid": "12345",
            "href": "https://mx/_ABC--",
            "doclinks": {"href": "https://mx/_ABC--/doclinks"},
        }
        TicketAnexo.objects.create(
            ticket=self.ticket,
            arquivo=ContentFile(b"evidencia", name="print.png"),
        )
        i1 = TicketInteracao.objects.create(
            ticket=self.ticket, autor=self.user, mensagem="primeira"
        )
        TicketInteracao.objects.create(
            ticket=self.ticket, autor=self.user, mensagem="segunda"
        )
        InteracaoAnexo.objects.create(
            interacao=i1, arquivo=ContentFile(b"doc", name="log.txt"),
            maximo_doclink_id="antigo",
        )

        self._run()

        # Anexos da abertura vão pelo href de doclinks devolvido na criação.
        mock_anexos_criacao.assert_called_once()
        self.assertEqual(
            mock_anexos_criacao.call_args[0][0], "https://mx/_ABC--/doclinks"
        )
        # Chat reenviado em ordem cronológica.
        self.assertEqual(mock_wl.call_count, 2)
        mensagens = [c[0][1].mensagem for c in mock_wl.call_args_list]
        self.assertEqual(mensagens, ["primeira", "segunda"])
        # Anexos do chat reenviados (doclink_id antigo morreu com a SR).
        mock_anexos_chat.assert_called_once()

    @patch("tickets.services.MaximoSenderService.enviar_anexos_criacao")
    @patch("tickets.services.MaximoSenderService.enviar_interacao")
    @patch(CONSULTA_SR, return_value=None)
    @patch("tickets.services.MaximoSenderService.criar_sr")
    def test_flags_desligam_anexos_e_worklogs(
        self, mock_criar, mock_href, mock_wl, mock_anexos_criacao
    ):
        mock_criar.return_value = {
            "ticketid": "12345", "href": "https://mx/_ABC--",
            "doclinks": {"href": "https://mx/_ABC--/doclinks"},
        }
        TicketAnexo.objects.create(
            ticket=self.ticket, arquivo=ContentFile(b"x", name="a.png")
        )
        TicketInteracao.objects.create(
            ticket=self.ticket, autor=self.user, mensagem="oi"
        )
        self._run("--sem-anexos", "--sem-worklogs")
        mock_anexos_criacao.assert_not_called()
        mock_wl.assert_not_called()

    @patch(CONSULTA_SR, return_value=None)
    @patch("tickets.services.MaximoSenderService.criar_sr")
    def test_por_maximo_id_resolve_pelo_numero_da_sr(self, mock_criar, mock_href):
        # A lista do portal mostra o maximo_id, não o pk: é esse número que o
        # usuário tem à mão quando precisa recriar.
        mock_criar.return_value = {"ticketid": "12345", "href": "https://mx/_ABC--"}
        out = StringIO()
        call_command("recriar_sr_maximo", "9001", "--por-maximo-id", stdout=out)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.maximo_id, "12345")
        self.assertIn("9001 -> 12345", out.getvalue())

    def test_por_maximo_id_avisa_numero_inexistente(self):
        out = StringIO()
        call_command("recriar_sr_maximo", "7777", "--por-maximo-id", "--dry-run", stdout=out)
        self.assertIn("maximo_id inexistente(s)", out.getvalue())
        self.assertIn("7777", out.getvalue())


class AnexoXlsmTest(SimpleTestCase):
    """.xlsm (Excel com macro) aceito no chat e na criação; conteúdo precisa ser ZIP."""

    def _arquivo(self, nome, conteudo):
        from django.core.files.uploadedfile import SimpleUploadedFile
        return SimpleUploadedFile(nome, conteudo)

    def test_xlsm_valido_aceito(self):
        from .forms import _validar_anexo_comum
        arquivo = self._arquivo("planilha.xlsm", b"PK\x03\x04xlsmbytes")
        self.assertIs(_validar_anexo_comum(arquivo), arquivo)

    def test_xlsm_com_conteudo_falso_rejeitado(self):
        from django.core.exceptions import ValidationError
        from .forms import _validar_anexo_comum
        with self.assertRaises(ValidationError):
            _validar_anexo_comum(self._arquivo("virus.xlsm", b"MZ\x90\x00exe"))


class LoginBruteForceTests(TestCase):
    """Lockout do axes não pode ser contornado variando maiúsculas/espaços do
    e-mail: o EmailBackend busca por email__iexact, então o contador do axes
    precisa usar a mesma chave normalizada."""

    SENHA = "SenhaCorreta#2026"

    def setUp(self):
        self.user = Cliente.objects.create_user(
            email="joao@empresa.com", username="joao", password=self.SENHA,
        )
        self.user.precisa_trocar_senha = False
        self.user.save(update_fields=["precisa_trocar_senha"])
        self.url = reverse("tickets:login")

    def _login(self, username: str, password: str):
        return self.client.post(self.url, {"username": username, "password": password})

    def test_variar_caixa_do_email_nao_contorna_lockout(self):
        variantes = [
            "Joao@empresa.com", "JOAO@empresa.com", "jOao@empresa.com",
            "joAo@EMPRESA.com", " joao@empresa.com ",
        ]
        for variante in variantes:
            self._login(variante, "senha-errada")

        resp = self._login("joao@empresa.com", self.SENHA)

        self.assertEqual(resp.status_code, settings.AXES_HTTP_RESPONSE_CODE)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_login_valido_com_caixa_diferente_continua_funcionando(self):
        resp = self._login("JOAO@Empresa.com", self.SENHA)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(int(self.client.session["_auth_user_id"]), self.user.pk)

    def test_axes_username_normaliza(self):
        from tickets.backend import axes_username
        req = RequestFactory().post("/login/", {"username": "  Fulano@X.COM "})
        self.assertEqual(axes_username(req, {"username": " A@B.Com "}), "a@b.com")
        self.assertEqual(axes_username(req, None), "fulano@x.com")
        self.assertEqual(axes_username(req, {}), "fulano@x.com")


class ClientIpAxesTests(SimpleTestCase):
    """IP do cliente para o axes: X-Real-IP só é confiável quando o nginx
    sobrescreve o header (flag AXES_CONFIAR_X_REAL_IP). Sem a flag, um header
    forjado pelo atacante não pode trocar o IP contado."""

    def setUp(self):
        self.factory = RequestFactory()

    def _req(self, **meta):
        return self.factory.get("/login/", REMOTE_ADDR="127.0.0.1", **meta)

    @override_settings(AXES_CONFIAR_X_REAL_IP=False)
    def test_sem_flag_ignora_x_real_ip(self):
        from tickets.backend import axes_client_ip
        req = self._req(HTTP_X_REAL_IP="203.0.113.9")
        self.assertEqual(axes_client_ip(req), "127.0.0.1")

    @override_settings(AXES_CONFIAR_X_REAL_IP=True)
    def test_com_flag_usa_x_real_ip(self):
        from tickets.backend import axes_client_ip
        req = self._req(HTTP_X_REAL_IP=" 203.0.113.9 ")
        self.assertEqual(axes_client_ip(req), "203.0.113.9")

    @override_settings(AXES_CONFIAR_X_REAL_IP=True)
    def test_com_flag_sem_header_cai_no_remote_addr(self):
        from tickets.backend import axes_client_ip
        self.assertEqual(axes_client_ip(self._req()), "127.0.0.1")


_MEDIA_TMP = tempfile.mkdtemp(prefix="portal_media_acl_")


@override_settings(
    USE_S3=False,
    MEDIA_ROOT=_MEDIA_TMP,
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)
class AnexosAberturaACLTests(TestCase):
    """Anexos da abertura (documento de requisição e evidências) passam por
    view com ACL, como os do chat. Link direto para /media/ deixaria o
    arquivo acessível sem login quando o nginx serve a pasta."""

    def setUp(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        self.dono = Cliente.objects.create_user(
            email="dono-acl@corp.com", username="dono_acl", password="x", location="CORP",
        )
        self.invasor = Cliente.objects.create_user(
            email="invasor-acl@outra.com", username="invasor_acl", password="x", location="OUTRA",
        )
        for u in (self.dono, self.invasor):
            u.precisa_trocar_senha = False
            u.save(update_fields=["precisa_trocar_senha"])

        self.ticket = Ticket.objects.create(
            cliente=self.dono, sumario="Abertura", descricao="desc",
            documento_requisicao=SimpleUploadedFile("requisicao.docx", b"PK\x03\x04doc"),
        )
        self.anexo = TicketAnexo.objects.create(
            ticket=self.ticket, arquivo=SimpleUploadedFile("evidencia.pdf", b"%PDF-1.4 x"),
        )
        self.url_doc = reverse("tickets:download_documento_requisicao", args=[self.ticket.pk])
        self.url_anexo = reverse("tickets:download_anexo_ticket", args=[self.anexo.pk])

    def _conteudo(self, resp) -> bytes:
        return b"".join(resp.streaming_content)

    def test_dono_baixa_documento_requisicao(self):
        self.client.force_login(self.dono)
        resp = self.client.get(self.url_doc)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("attachment", resp["Content-Disposition"])
        self.assertEqual(self._conteudo(resp), b"PK\x03\x04doc")

    def test_dono_baixa_anexo_de_evidencia(self):
        self.client.force_login(self.dono)
        resp = self.client.get(self.url_anexo)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._conteudo(resp), b"%PDF-1.4 x")

    def test_outra_empresa_nao_baixa(self):
        self.client.force_login(self.invasor)
        for url in (self.url_doc, self.url_anexo):
            resp = self.client.get(url)
            self.assertRedirects(resp, reverse("tickets:meus_tickets"))

    def test_anonimo_vai_para_login(self):
        for url in (self.url_doc, self.url_anexo):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 302)
            self.assertIn("/login/", resp["Location"])

    def test_ticket_sem_documento_volta_ao_detalhe(self):
        sem_doc = Ticket.objects.create(cliente=self.dono, sumario="s", descricao="d")
        self.client.force_login(self.dono)
        resp = self.client.get(
            reverse("tickets:download_documento_requisicao", args=[sem_doc.pk])
        )
        self.assertRedirects(resp, reverse("tickets:detalhe_ticket", args=[sem_doc.pk]))

    def test_detalhe_nao_expoe_link_direto_de_media(self):
        self.client.force_login(self.dono)
        html = self.client.get(
            reverse("tickets:detalhe_ticket", args=[self.ticket.pk])
        ).content.decode()
        self.assertNotIn(settings.MEDIA_URL, html)
        self.assertIn(self.url_doc, html)
        self.assertIn(self.url_anexo, html)


import html as _html
import re as _re
from types import SimpleNamespace
from tickets.services import MaximoEmailService


class CorpoListenerInjecaoTests(SimpleTestCase):
    """O e-mail do Listener do Maximo usa um bloco #MAXIMO_EMAIL_BEGIN..END
    com atributos `SR#CAMPO=valor` separados por `;`. Texto do cliente
    (sumário/descrição) não pode abrir bloco nem criar atributo, nem mesmo
    via entidade HTML, que o Maximo decodifica ao converter o corpo."""

    def _corpo(self, sumario="Sumário", descricao="Descrição") -> str:
        ticket = SimpleNamespace(
            sumario=sumario, descricao=descricao, prioridade=3,
            ambiente=SimpleNamespace(numero_ativo="ATIVO1"),
            area=SimpleNamespace(nome_area="SUPORTE"),
        )
        usuario = SimpleNamespace(location="CORP", person_id="PESSOA1")
        return MaximoEmailService.gerar_corpo_maximo(ticket, usuario)

    def _como_maximo_le(self, corpo: str) -> str:
        texto = _re.sub(r"<br\s*/?>", "\n", corpo, flags=_re.I)
        return _html.unescape(texto)

    def _atributos(self, corpo: str) -> list[tuple[str, str]]:
        texto = self._como_maximo_le(corpo)
        self.assertEqual(len(_re.findall(r"#MAXIMO_EMAIL_BEGIN", texto, _re.I)), 1)
        self.assertEqual(len(_re.findall(r"#MAXIMO_EMAIL_END", texto, _re.I)), 1)
        bloco = _re.search(r"#MAXIMO_EMAIL_BEGIN(.*)#MAXIMO_EMAIL_END", texto, _re.I | _re.S).group(1)
        pares = []
        for item in bloco.split(";"):
            if item.strip():
                chave, _, valor = item.partition("=")
                pares.append((chave.strip().upper(), valor.strip()))
        return pares

    def _chaves(self, corpo: str) -> list[str]:
        return [k for k, _ in self._atributos(corpo)]

    def test_corpo_normal_tem_os_atributos_esperados(self):
        chaves = self._chaves(self._corpo())
        for esperado in ("SR#DESCRIPTION", "SR#ASSETNUM", "SR#SITEID", "LSNRACTION", "SR#TICKETID"):
            self.assertEqual(chaves.count(esperado), 1, esperado)

    def test_sumario_nao_injeta_atributo_com_ponto_e_virgula(self):
        corpo = self._corpo(sumario="Erro;SR#SITEID=HACK;SR#AFFECTEDPERSONID=OUTRO")
        chaves = self._chaves(corpo)
        self.assertEqual(chaves.count("SR#SITEID"), 1)
        self.assertEqual(chaves.count("SR#AFFECTEDPERSONID"), 1)
        self.assertIn("HACK", dict(self._atributos(corpo))["SR#DESCRIPTION"])

    def test_sumario_nao_injeta_via_entidade_html(self):
        corpo = self._corpo(sumario="Erro&#59;SR#SITEID=HACK&#x3b;LSNRACTION=DELETE")
        chaves = self._chaves(corpo)
        self.assertEqual(chaves.count("SR#SITEID"), 1)
        self.assertEqual(chaves.count("LSNRACTION"), 1)

    def test_descricao_nao_abre_bloco_falso(self):
        corpo = self._corpo(descricao="texto\n#MAXIMO_EMAIL_BEGIN\nSR#SITEID=HACK;\n#MAXIMO_EMAIL_END")
        self.assertEqual(self._chaves(corpo).count("SR#SITEID"), 1)

    def test_descricao_nao_abre_bloco_com_caixa_ou_entidade(self):
        corpo = self._corpo(descricao="#maximo_email_begin x &#35;MAXIMO_EMAIL_BEGIN y &#x23;Maximo_Email_End")
        self.assertEqual(self._chaves(corpo).count("SR#SITEID"), 1)

    def test_html_do_cliente_nao_vira_tag(self):
        corpo = self._corpo(sumario="&lt;img src=x onerror=alert(1)&gt;", descricao="&lt;script&gt;x&lt;/script&gt;")
        self.assertNotIn("<img", corpo.lower())
        self.assertNotIn("<script", corpo.lower())

    def test_texto_comum_preservado(self):
        corpo = self._corpo(sumario="Erro no relatório de OS", descricao="linha 1\nlinha 2; com ponto e vírgula")
        self.assertEqual(dict(self._atributos(corpo))["SR#DESCRIPTION"], "Erro no relatório de OS")
        self.assertIn("linha 1<br>linha 2; com ponto e vírgula", corpo)


from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.oath import totp as _totp
from django_otp.plugins.otp_totp.models import TOTPDevice


# Manifest local pode não ter o CSS do django-otp até rodar collectstatic.
@override_settings(STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class AdminSuperuser2FATests(TestCase):
    """Admin só para superusuário verificado por TOTP. is_staff marca
    consultor no portal e não pode bastar para entrar no admin."""

    def setUp(self):
        self.senha = "Senha-forte-123"
        self.admin = Cliente.objects.create_superuser(
            email="root-2fa@corp.com", username="root_2fa", password=self.senha,
        )
        self.consultor = Cliente.objects.create_user(
            email="consultor-2fa@corp.com", username="consultor_2fa",
            password=self.senha, is_staff=True,
        )
        for u in (self.admin, self.consultor):
            u.precisa_trocar_senha = False
            u.save(update_fields=["precisa_trocar_senha"])
        self.device = TOTPDevice.objects.create(user=self.admin, name="admin", confirmed=True)
        self.url_index = reverse("admin:index")
        self.url_login = reverse("admin:login")

    def _verificar_sessao(self, device: TOTPDevice) -> None:
        sessao = self.client.session
        sessao[DEVICE_ID_SESSION_KEY] = device.persistent_id
        sessao.save()

    def _token(self) -> str:
        return f"{_totp(self.device.bin_key, step=self.device.step, t0=self.device.t0, digits=self.device.digits):06d}"

    def test_consultor_staff_nao_entra_no_admin(self):
        self.client.force_login(self.consultor)
        resp = self.client.get(self.url_index)
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp["Location"].startswith(self.url_login))

    def test_superuser_sem_2fa_nao_entra(self):
        self.client.force_login(self.admin)
        resp = self.client.get(self.url_index)
        self.assertEqual(resp.status_code, 302)

    def test_superuser_com_2fa_entra(self):
        self.client.force_login(self.admin)
        self._verificar_sessao(self.device)
        self.assertEqual(self.client.get(self.url_index).status_code, 200)

    def test_login_admin_com_senha_e_token(self):
        resp = self.client.post(self.url_login, {
            "username": self.admin.username, "password": self.senha,
            "otp_device": self.device.persistent_id, "otp_token": self._token(),
            "next": self.url_index,
        })
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.client.get(self.url_index).status_code, 200)

    def test_login_admin_sem_token_nao_entra(self):
        self.client.post(self.url_login, {"username": self.admin.username, "password": self.senha})
        self.assertEqual(self.client.get(self.url_index).status_code, 302)

    def test_login_admin_recusa_consultor(self):
        resp = self.client.post(self.url_login, {
            "username": self.consultor.username, "password": self.senha,
        })
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_command_cria_dispositivo_e_mostra_qr(self):
        TOTPDevice.objects.all().delete()
        out = StringIO()
        call_command("configurar_2fa_admin", self.admin.email.upper(), stdout=out)
        device = TOTPDevice.objects.get(user=self.admin)
        self.assertTrue(device.confirmed)
        self.assertIn("otpauth://totp/", out.getvalue())

    def test_command_recusa_nao_superuser(self):
        with self.assertRaises(CommandError):
            call_command("configurar_2fa_admin", self.consultor.email, stdout=StringIO())
        self.assertFalse(TOTPDevice.objects.filter(user=self.consultor).exists())

    def test_command_nao_duplica_sem_substituir(self):
        with self.assertRaises(CommandError):
            call_command("configurar_2fa_admin", self.admin.email, stdout=StringIO())
        call_command("configurar_2fa_admin", self.admin.email, "--substituir", stdout=StringIO())
        self.assertEqual(TOTPDevice.objects.filter(user=self.admin).count(), 1)
        self.assertNotEqual(TOTPDevice.objects.get(user=self.admin).pk, self.device.pk)


from tickets.audit import mascarar_email


class NotificacaoLidaPostTests(TestCase):
    """Marcar como lida muda estado: só POST (GET via <img> de outro site
    marcaria a notificação sem o usuário ver)."""

    def setUp(self):
        self.user = Cliente.objects.create_user(
            email="notif-post@corp.com", username="notif_post", password="x", location="CORP",
        )
        self.user.precisa_trocar_senha = False
        self.user.save(update_fields=["precisa_trocar_senha"])
        self.ticket = Ticket.objects.create(cliente=self.user, sumario="S", descricao="D")
        self.notif = Notificacao.objects.create(
            destinatario=self.user, ticket=self.ticket, mensagem="m",
        )
        self.url = reverse("tickets:marcar_notificacao_lida", args=[self.notif.pk])
        self.client.force_login(self.user)

    def test_get_nao_marca_como_lida(self):
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 405)
        self.notif.refresh_from_db()
        self.assertFalse(self.notif.lida)

    def test_post_marca_e_redireciona_para_ticket(self):
        resp = self.client.post(self.url)
        self.assertRedirects(resp, reverse("tickets:detalhe_ticket", args=[self.ticket.pk]),
                             fetch_redirect_response=False)
        self.notif.refresh_from_db()
        self.assertTrue(self.notif.lida)

    def test_link_externo_nao_vira_open_redirect(self):
        notif = Notificacao.objects.create(destinatario=self.user, mensagem="m", link="https://evil.example/x")
        resp = self.client.post(reverse("tickets:marcar_notificacao_lida", args=[notif.pk]))
        self.assertRedirects(resp, reverse("tickets:pagina_inicial"), fetch_redirect_response=False)

    def test_lista_do_sino_usa_form_post(self):
        resp = self.client.get(reverse("tickets:notificacoes_badge"))
        html = resp.json()["html"]
        self.assertIn(f'action="{self.url}"', html)
        self.assertIn('method="post"', html)
        self.assertNotIn(f'href="{self.url}"', html)


class RemoverAnexosIdInvalidoTests(TestCase):
    """remover_anexos com valor que não é UUID devolvia 500 (ValidationError
    no filter pk__in). Agora é 400 sem alterar a mensagem."""

    def setUp(self):
        self.user = Cliente.objects.create_user(
            email="rm-anexo@corp.com", username="rm_anexo", password="x", location="CORP",
        )
        self.user.precisa_trocar_senha = False
        self.user.save(update_fields=["precisa_trocar_senha"])
        ticket = Ticket.objects.create(cliente=self.user, sumario="S", descricao="D")
        self.interacao = TicketInteracao.objects.create(ticket=ticket, autor=self.user, mensagem="original")
        self.client.force_login(self.user)

    def test_id_invalido_devolve_400(self):
        resp = self.client.post(
            reverse("tickets:editar_interacao", args=[self.interacao.pk]),
            {"mensagem": "nova", "remover_anexos": ["nao-e-uuid"]},
        )
        self.assertEqual(resp.status_code, 400)
        self.interacao.refresh_from_db()
        self.assertEqual(self.interacao.mensagem, "original")


class MascararEmailLogTests(TestCase):
    """Log de login não grava o e-mail completo (nem uma senha digitada
    por engano no campo de e-mail)."""

    def test_mascara(self):
        self.assertEqual(mascarar_email("gustavo@empresa.com"), "gu***@empresa.com")
        self.assertEqual(mascarar_email("a@x.com"), "a***@x.com")
        self.assertEqual(mascarar_email("SenhaDigitadaErrado123"), "Se***")
        self.assertEqual(mascarar_email(""), "")
        self.assertEqual(mascarar_email(None), "")

    def test_login_falho_nao_loga_email_completo(self):
        Cliente.objects.create_user(email="log-pii@corp.com", username="log_pii", password="certa")
        with self.assertLogs("tickets.backend", level="INFO") as logs:
            self.client.post(reverse("tickets:login"), {"username": "log-pii@corp.com", "password": "errada"})
            self.client.post(reverse("tickets:login"), {"username": "naoexiste@corp.com", "password": "x"})
        saida = "\n".join(logs.output)
        self.assertNotIn("log-pii@corp.com", saida)
        self.assertNotIn("naoexiste@corp.com", saida)
        self.assertIn("lo***@corp.com", saida)
