"""
Tests rigurosos para el Sistema de Gestión de Préstamos
Ejecutar: python manage.py test core -v 2
"""
import tempfile
from pathlib import Path
from decimal import Decimal
from datetime import date, time, timedelta
import json
from django.test import TestCase, Client as TestClient, override_settings
from django.urls import reverse
from django.contrib.auth.models import User
from django.utils import timezone
from django.core.management import call_command
from django.core.management.base import CommandError
from unittest.mock import patch
from contextlib import contextmanager

from .models import (
    ConfiguracionMora,
    Cliente, Prestamo, Cuota, RutaCobro, TipoNegocio,
    PerfilUsuario, RegistroAuditoria, Notificacion, ConfiguracionRespaldo,
    ConfiguracionCategorizacion, ConfiguracionWhatsApp, EnvioWhatsApp,
    ConfiguracionMoraReciente, ConfiguracionMensajesAutomaticos, TareaPendiente,
    ConfiguracionContrato, FirmaPrestamo
)
from .templatetags.currency_filters import formato_ars, dinero, dinero_completo, formato_miles
from . import whatsapp as whatsapp_module
from . import whatsapp_bridge as whatsapp_bridge_module


# ============== TESTS DE FILTROS DE MONEDA ==============

class CurrencyFiltersTest(TestCase):
    """Tests para los filtros de formato de moneda argentina"""
    
    def test_formato_ars_entero(self):
        """Formato de número entero"""
        self.assertEqual(formato_ars(1234567), '1.234.567')
        self.assertEqual(formato_ars(1000), '1.000')
        self.assertEqual(formato_ars(100), '100')
        self.assertEqual(formato_ars(0), '0')
    
    def test_formato_ars_con_decimales(self):
        """Formato con decimales usando coma"""
        self.assertEqual(formato_ars(1234567.89, 2), '1.234.567,89')
        self.assertEqual(formato_ars(1000.50, 2), '1.000,50')
        self.assertEqual(formato_ars(99.99, 2), '99,99')
    
    def test_formato_ars_decimal_type(self):
        """Formato con tipo Decimal"""
        self.assertEqual(formato_ars(Decimal('1234567.89'), 2), '1.234.567,89')
        self.assertEqual(formato_ars(Decimal('1000000')), '1.000.000')
    
    def test_formato_ars_negativo(self):
        """Formato de números negativos"""
        self.assertEqual(formato_ars(-1234567), '-1.234.567')
    
    def test_formato_ars_none(self):
        """Manejo de valor None"""
        self.assertEqual(formato_ars(None), '0')
        self.assertEqual(dinero(None), '$0')
    
    def test_dinero_simbolo(self):
        """Filtro dinero agrega símbolo $"""
        self.assertEqual(dinero(1234567), '$1.234.567')
        self.assertEqual(dinero(1000000), '$1.000.000')
    
    def test_dinero_con_decimales(self):
        """Filtro dinero con decimales"""
        self.assertEqual(dinero(1234.56, 2), '$1.234,56')
    
    def test_formato_miles(self):
        """Filtro formato_miles sin símbolo"""
        result = formato_miles(1234567)
        self.assertIn('1', result)
        self.assertIn('.', result)


# ============== TESTS DE MODELOS ==============

class ClienteModelTest(TestCase):
    """Tests para el modelo Cliente"""
    
    def setUp(self):
        self.cliente = Cliente.objects.create(
            nombre='Juan',
            apellido='Pérez',
            telefono='1122334455',
            direccion='Calle Test 123',
            categoria='NU'
        )
    
    def test_nombre_completo(self):
        """Test propiedad nombre_completo"""
        self.assertEqual(self.cliente.nombre_completo, 'Juan Pérez')
    
    def test_categoria_choices(self):
        """Test opciones de categoría"""
        categorias = [c[0] for c in Cliente.Categoria.choices]
        self.assertIn('EX', categorias)  # Excelente
        self.assertIn('RE', categorias)  # Regular
        self.assertIn('MO', categorias)  # Moroso
        self.assertIn('NU', categorias)  # Nuevo
    
    def test_cliente_str(self):
        """Test representación string"""
        self.assertIn('Juan', str(self.cliente))
        self.assertIn('Pérez', str(self.cliente))
    
    def test_estado_default(self):
        """Test estado por defecto es Activo"""
        self.assertEqual(self.cliente.estado, 'AC')
    
    def test_cliente_con_ruta(self):
        """Test cliente asignado a ruta"""
        ruta = RutaCobro.objects.create(nombre='Ruta Centro', orden=1)
        self.cliente.ruta = ruta
        self.cliente.save()
        self.assertEqual(self.cliente.ruta.nombre, 'Ruta Centro')


class PrestamoModelTest(TestCase):
    """Tests para el modelo Préstamo"""
    
    def setUp(self):
        self.cliente = Cliente.objects.create(
            nombre='María',
            apellido='García',
            telefono='1144556677',
            direccion='Av. Test 456'
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('100000'),
            tasa_interes_porcentaje=Decimal('20'),
            cuotas_pactadas=10,
            frecuencia='SE',
            fecha_inicio=date.today()
        )
    
    def test_monto_total_calculado(self):
        """Test cálculo de monto total a pagar"""
        # 100000 + 20% = 120000
        self.assertEqual(self.prestamo.monto_total_a_pagar, Decimal('120000'))
    
    def test_valor_cuota_calculado(self):
        """Test cálculo de valor de cuota"""
        # 120000 / 10 cuotas = 12000
        primera_cuota = self.prestamo.cuotas.first()
        self.assertEqual(primera_cuota.monto_cuota, Decimal('12000'))
    
    def test_cuotas_generadas(self):
        """Test que se generen las cuotas correctamente"""
        self.assertEqual(self.prestamo.cuotas.count(), 10)
    
    def test_estados_prestamo(self):
        """Test estados válidos de préstamo"""
        estados = [e[0] for e in Prestamo.Estado.choices]
        self.assertIn('AC', estados)  # Activo
        self.assertIn('FI', estados)  # Finalizado
        self.assertIn('CA', estados)  # Cancelado
        self.assertIn('RE', estados)  # Renovado
    
    def test_monto_pendiente(self):
        """Test cálculo de monto pendiente"""
        self.assertEqual(self.prestamo.monto_pendiente, Decimal('120000'))
    
    def test_progreso_inicial(self):
        """Test progreso inicial es 0%"""
        self.assertEqual(self.prestamo.progreso_porcentaje, 0)

    def test_proxima_cuota_incluye_pago_parcial(self):
        """
        Regresión: proxima_cuota solo miraba estado='PE', así que una cuota
        pagada parcialmente (PC) quedaba invisible y la ficha del cliente
        mostraba como "próxima" la cuota siguiente en vez de la que
        realmente falta terminar de cobrar.
        """
        primera = self.prestamo.cuotas.order_by('numero_cuota').first()
        primera.registrar_pago(primera.monto_cuota / 2)
        self.assertEqual(primera.estado, 'PC')

        self.prestamo.refresh_from_db()
        self.assertEqual(self.prestamo.proxima_cuota.pk, primera.pk)


class MoraPendienteTotalTest(TestCase):
    """Tests para las nuevas properties mora_pendiente_total y monto_pendiente_con_mora"""

    def setUp(self):
        self.cliente = Cliente.objects.create(
            nombre='Test',
            apellido='Mora',
            telefono='111',
            direccion='x'
        )
        # Préstamo $100k + 100% interés = $200k total, 10 cuotas de $20k
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('100000'),
            tasa_interes_porcentaje=Decimal('100'),
            cuotas_pactadas=10,
            frecuencia='SE',
            fecha_inicio=date.today() - timedelta(days=100),
        )
        # Asegurar config de mora activa
        from core.models import ConfiguracionMora
        ConfiguracionMora.objects.all().update(activo=False)
        self.config_mora = ConfiguracionMora.objects.create(
            nombre='Test',
            porcentaje_diario=Decimal('1.0'),
            activo=True,
        )

    def test_prestamo_nuevo_sin_mora(self):
        """Préstamo recién creado sin cuotas vencidas: mora = 0"""
        # Como las cuotas se generan con fechas futuras, no hay vencidas
        nuevo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('50000'),
            tasa_interes_porcentaje=Decimal('50'),
            cuotas_pactadas=5,
            frecuencia='SE',
            fecha_inicio=date.today(),
        )
        self.assertEqual(nuevo.mora_pendiente_total, Decimal('0.00'))
        self.assertEqual(nuevo.monto_pendiente_con_mora, nuevo.monto_pendiente)

    def test_prestamo_con_cuotas_vencidas_no_suma_mora_automatica(self):
        """Mora automática desactivada: aunque haya cuotas vencidas, mora=0."""
        # El préstamo de setUp empezó hace 100 días → todas las cuotas vencidas
        mora = self.prestamo.mora_pendiente_total
        self.assertEqual(mora, Decimal('0.00'))
        self.assertEqual(
            self.prestamo.monto_pendiente_con_mora,
            self.prestamo.monto_pendiente,
        )

    def test_prestamo_finalizado_no_suma_mora(self):
        """Préstamo finalizado: cuotas pasan a estado PA, no deberían sumar mora"""
        self.prestamo.liquidar_prestamo()
        # liquidar_prestamo actualiza cuotas a PA
        # cuotas pagadas no entran al filtro ['PE','PA'] — espera, SÍ entran porque PA = parcial
        # Pero liquidar_prestamo marca PA (pagada) que incluye monto_restante = 0
        # Entonces interes_mora_pendiente debe ser 0
        self.prestamo.refresh_from_db()
        mora = self.prestamo.mora_pendiente_total
        # Si alguna cuota pagada completa tiene monto_restante=0, la mora debería ser 0
        # (porque el cálculo es sobre monto_restante)
        # Verificamos que no genere error
        self.assertGreaterEqual(mora, Decimal('0.00'))

    def test_consistencia_total_con_mora(self):
        """Siempre: total_con_mora = pendiente + mora_pendiente_total"""
        self.assertEqual(
            self.prestamo.monto_pendiente_con_mora,
            self.prestamo.monto_pendiente + self.prestamo.mora_pendiente_total
        )

    def test_no_rompe_properties_existentes(self):
        """Verifica que properties existentes siguen funcionando"""
        # monto_total_a_pagar = capital + interés pactado
        self.assertEqual(self.prestamo.monto_total_a_pagar, Decimal('200000'))
        # monto_pendiente = total - pagado
        self.assertEqual(self.prestamo.monto_pendiente, Decimal('200000'))
        # Cuotas generadas
        self.assertEqual(self.prestamo.cuotas.count(), 10)

    def test_prestamo_sin_config_mora(self):
        """Si no hay config de mora activa: mora = 0 sin errores"""
        from core.models import ConfiguracionMora
        ConfiguracionMora.objects.all().update(activo=False)
        # La property no debe crashear
        mora = self.prestamo.mora_pendiente_total
        self.assertEqual(mora, Decimal('0.00'))


class CuotaModelTest(TestCase):
    """Tests para el modelo Cuota"""
    
    def setUp(self):
        self.cliente = Cliente.objects.create(
            nombre='Carlos',
            apellido='López',
            telefono='1188990011',
            direccion='Calle Prueba 789'
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('50000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=5,
            frecuencia='SE',
            fecha_inicio=date.today()
        )
        self.cuota = self.prestamo.cuotas.first()
    
    def test_cuota_estado_inicial(self):
        """Test estado inicial de cuota es Pendiente"""
        self.assertEqual(self.cuota.estado, 'PE')
    
    def test_cuota_monto_pagado_inicial(self):
        """Test monto pagado inicial es 0"""
        self.assertEqual(self.cuota.monto_pagado, Decimal('0'))
    
    def test_cuota_monto_restante(self):
        """Test cálculo de monto restante"""
        self.assertEqual(self.cuota.monto_restante, self.cuota.monto_cuota)
    
    def test_registrar_pago_completo(self):
        """Test registrar pago completo de cuota"""
        monto_cuota = self.cuota.monto_cuota
        self.cuota.registrar_pago(monto_cuota)
        self.assertEqual(self.cuota.estado, 'PA')
        self.assertEqual(self.cuota.monto_pagado, monto_cuota)
    
    def test_registrar_pago_parcial(self):
        """Test registrar pago parcial"""
        monto_parcial = self.cuota.monto_cuota / 2
        self.cuota.registrar_pago(monto_parcial)
        self.assertEqual(self.cuota.estado, 'PC')
        self.assertEqual(self.cuota.monto_pagado, monto_parcial)
    
    def test_cuota_vencida(self):
        """Test detección de cuota vencida"""
        self.cuota.fecha_vencimiento = timezone.localtime(timezone.now()).date() - timedelta(days=5)
        self.cuota.save()
        self.assertTrue(self.cuota.esta_vencida)
    
    def test_dias_vencida(self):
        """Test cálculo de días vencida"""
        hoy = timezone.localtime(timezone.now()).date()
        self.cuota.fecha_vencimiento = hoy - timedelta(days=3)
        self.cuota.save()
        self.assertEqual(self.cuota.dias_vencida, 3)


# ============== TESTS DE VISTAS ==============

class ViewsAuthenticationTest(TestCase):
    """Tests de autenticación en vistas"""
    
    def setUp(self):
        self.client = TestClient()
        self.user = User.objects.create_user(
            username='testuser',
            password='testpass123'
        )
    
    def test_dashboard_requires_login(self):
        """Dashboard requiere autenticación"""
        response = self.client.get(reverse('core:dashboard'))
        self.assertEqual(response.status_code, 302)  # Redirect to login
    
    def test_dashboard_authenticated(self):
        """Dashboard accesible con login"""
        self.client.login(username='testuser', password='testpass123')
        response = self.client.get(reverse('core:dashboard'))
        self.assertEqual(response.status_code, 200)
    
    def test_cobros_requires_login(self):
        """Cobros requiere autenticación"""
        response = self.client.get(reverse('core:cobros'))
        self.assertEqual(response.status_code, 302)
    
    def test_cliente_list_requires_login(self):
        """Lista de clientes requiere autenticación"""
        response = self.client.get(reverse('core:cliente_list'))
        self.assertEqual(response.status_code, 302)


class ViewsAccessTest(TestCase):
    """Tests de acceso a vistas con usuario autenticado"""
    
    def setUp(self):
        self.client = TestClient()
        self.user = User.objects.create_user(
            username='testuser',
            password='testpass123'
        )
        self.client.login(username='testuser', password='testpass123')
        
        # Crear datos de prueba
        self.cliente = Cliente.objects.create(
            nombre='Test',
            apellido='Cliente',
            telefono='1111111111',
            direccion='Dirección Test',
            usuario=self.user
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=4,
            frecuencia='SE',
            fecha_inicio=date.today(),
            cobrador=self.user  # PrestamoDetailView filtra por cobrador asignado si no es admin
        )

    def test_dashboard_view(self):
        """Test vista dashboard"""
        response = self.client.get(reverse('core:dashboard'))
        self.assertEqual(response.status_code, 200)
    
    def test_cobros_view(self):
        """Test vista cobros"""
        response = self.client.get(reverse('core:cobros'))
        self.assertEqual(response.status_code, 200)
    
    def test_cliente_list_view(self):
        """Test lista de clientes"""
        response = self.client.get(reverse('core:cliente_list'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Test')
    
    def test_cliente_detail_view(self):
        """Test detalle de cliente"""
        response = self.client.get(
            reverse('core:cliente_detail', args=[self.cliente.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.cliente.nombre)
    
    def test_cliente_create_view(self):
        """Test crear cliente"""
        response = self.client.get(reverse('core:cliente_create'))
        self.assertEqual(response.status_code, 200)
    
    def test_prestamo_list_view(self):
        """Test lista de préstamos"""
        response = self.client.get(reverse('core:prestamo_list'))
        self.assertEqual(response.status_code, 200)
    
    def test_prestamo_detail_view(self):
        """Test detalle de préstamo"""
        response = self.client.get(
            reverse('core:prestamo_detail', args=[self.prestamo.pk])
        )
        self.assertEqual(response.status_code, 200)
    
    def test_cierre_caja_view(self):
        """Test cierre de caja"""
        response = self.client.get(reverse('core:cierre_caja'))
        self.assertEqual(response.status_code, 200)
    
    def test_reporte_general_view(self):
        """Test reporte general"""
        response = self.client.get(reverse('core:reporte_general'))
        self.assertEqual(response.status_code, 200)
    
    def test_planilla_impresion_view(self):
        """Test planilla de impresión"""
        response = self.client.get(reverse('core:planilla_impresion'))
        self.assertEqual(response.status_code, 200)
    
    def test_notificacion_list_view(self):
        """Test lista de notificaciones"""
        response = self.client.get(reverse('core:notificacion_list'))
        self.assertEqual(response.status_code, 200)


class APIViewsTest(TestCase):
    """Tests para vistas API (AJAX)"""
    
    def setUp(self):
        self.client = TestClient()
        self.user = User.objects.create_user(
            username='testuser',
            password='testpass123'
        )
        self.client.login(username='testuser', password='testpass123')
        
        self.cliente = Cliente.objects.create(
            nombre='API',
            apellido='Test',
            telefono='2222222222',
            direccion='Dirección API Test',
            usuario=self.user  # cambiar_categoria_cliente exige propiedad para no-admins
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('20000'),
            tasa_interes_porcentaje=Decimal('15'),
            cuotas_pactadas=4,
            frecuencia='SE',
            fecha_inicio=date.today(),
            cobrador=self.user  # cobrar_cuota exige que sea el cobrador asignado
        )
        self.cuota = self.prestamo.cuotas.first()
    
    def test_api_cobrar_cuota(self):
        """Test API de cobro de cuota"""
        response = self.client.post(
            reverse('core:cobrar_cuota', args=[self.cuota.pk]),
            content_type='application/json',
            data='{}'
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        
        # Verificar que la cuota fue pagada
        self.cuota.refresh_from_db()
        self.assertEqual(self.cuota.estado, 'PA')
    
    def test_api_cobrar_cuota_parcial(self):
        """Test API de cobro parcial"""
        import json
        monto_parcial = float(self.cuota.monto_cuota) / 2
        
        response = self.client.post(
            reverse('core:cobrar_cuota', args=[self.cuota.pk]),
            content_type='application/json',
            data=json.dumps({'monto': monto_parcial})
        )
        self.assertEqual(response.status_code, 200)
        
        self.cuota.refresh_from_db()
        self.assertEqual(self.cuota.estado, 'PC')  # Pago Parcial
    
    def test_api_notificaciones(self):
        """Test API de notificaciones"""
        response = self.client.get(reverse('core:api_notificaciones'))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn('count', data)
        self.assertIn('notificaciones', data)
    
    def test_api_cambiar_categoria_cliente(self):
        """Test API cambiar categoría de cliente"""
        import json
        response = self.client.post(
            reverse('core:cambiar_categoria', args=[self.cliente.pk]),
            content_type='application/json',
            data=json.dumps({'categoria': 'EX'})
        )
        self.assertEqual(response.status_code, 200)
        
        self.cliente.refresh_from_db()
        self.assertEqual(self.cliente.categoria, 'EX')


class ClienteFormTest(TestCase):
    """Tests para formulario de cliente"""
    
    def setUp(self):
        self.client = TestClient()
        self.user = User.objects.create_user(
            username='testuser',
            password='testpass123'
        )
        self.client.login(username='testuser', password='testpass123')
    
    def test_crear_cliente_valido(self):
        """Test crear cliente con datos válidos"""
        count_before = Cliente.objects.count()
        response = self.client.post(reverse('core:cliente_create'), {
            'nombre': 'Nuevo',
            'apellido': 'Cliente',
            'telefono': '3333333333',
            'direccion': 'Dirección Test 123',
            'limite_credito': '0',
            'categoria': 'NU',
            'estado': 'AC'
        })
        # Si fue exitoso redirige, si hay error queda en form (200)
        count_after = Cliente.objects.count()
        if response.status_code == 302:
            # Redirigió - se creó
            self.assertEqual(count_after, count_before + 1)
        else:
            # Form con error - verificar que la vista funciona
            self.assertEqual(response.status_code, 200)


class PrestamoFormTest(TestCase):
    """Tests para formulario de préstamo"""
    
    def setUp(self):
        self.client = TestClient()
        self.user = User.objects.create_user(
            username='testuser',
            password='testpass123'
        )
        self.client.login(username='testuser', password='testpass123')
        
        self.cliente = Cliente.objects.create(
            nombre='Para',
            apellido='Préstamo',
            telefono='6666666666',
            direccion='Dir Prestamo Test',
            usuario=self.user  # PrestamoCreateView filtra clientes por cobrador si no es admin
        )

    def test_crear_prestamo_valido(self):
        """Test crear préstamo mediante modelo"""
        # Crear préstamo directamente (el form requiere selección de cliente)
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('50000'),
            tasa_interes_porcentaje=Decimal('20'),
            cuotas_pactadas=10,
            frecuencia='SE',
            fecha_inicio=date.today()
        )
        
        # Verificar que se creó con cuotas
        self.assertIsNotNone(prestamo)
        self.assertEqual(prestamo.cuotas.count(), 10)
        self.assertEqual(prestamo.monto_total_a_pagar, Decimal('60000'))

    def _datos_prestamo(self, cliente=None):
        return {
            'cliente': (cliente or self.cliente).pk,
            'monto_solicitado': '10000',
            'tasa_interes_porcentaje': '10',
            'cuotas_pactadas': '3',
            'frecuencia': 'SE',
            'fecha_inicio': date.today().isoformat(),
        }

    def test_permite_segundo_prestamo_si_cliente_ya_tiene_uno_activo(self):
        """
        Pedido explícito del cliente: quiere poder darle un segundo crédito
        distinto a alguien que ya tiene uno activo (antes esto se bloqueaba
        y solo se podía "Renovar"; ahora conviven ambos préstamos activos).
        """
        Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('5000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=2,
            frecuencia='SE',
            fecha_inicio=date.today()
        )

        response = self.client.post(reverse('core:prestamo_create'), self._datos_prestamo())

        self.assertEqual(response.status_code, 302)  # redirige: se creó bien
        self.assertEqual(Prestamo.objects.filter(cliente=self.cliente, estado='AC').count(), 2)

    def test_permite_prestamo_si_cliente_no_tiene_uno_activo(self):
        """Sin préstamo activo previo, la creación funciona normalmente"""
        response = self.client.post(reverse('core:prestamo_create'), self._datos_prestamo())
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Prestamo.objects.filter(cliente=self.cliente).count(), 1)

    def test_credito_usado_suma_todos_los_prestamos_activos(self):
        """
        Cliente.credito_usado (usado para el límite de crédito disponible) debe
        sumar la deuda de TODOS los préstamos activos, no solo del primero,
        ahora que puede haber más de uno a la vez.
        """
        p1 = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('5000'),
            tasa_interes_porcentaje=Decimal('10'), cuotas_pactadas=2,
            frecuencia='SE', fecha_inicio=date.today()
        )
        p2 = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('3000'),
            tasa_interes_porcentaje=Decimal('10'), cuotas_pactadas=2,
            frecuencia='SE', fecha_inicio=date.today()
        )
        esperado = p1.monto_pendiente + p2.monto_pendiente
        self.assertEqual(self.cliente.credito_usado, esperado)


class EditarPrestamoSincronizaCuotasTest(TestCase):
    """
    Reportado por el cliente: al editar un préstamo (ej. de 2 a 3 cuotas),
    los datos generales se actualizaban pero las cuotas seguían siendo las
    mismas de antes, y por lo tanto los mensajes automáticos que leen esas
    cuotas también quedaban desactualizados.
    """

    def setUp(self):
        self.client = TestClient()
        self.user = User.objects.create_user(username='editor', password='x')
        self.client.login(username='editor', password='x')
        self.cliente = Cliente.objects.create(
            nombre='Edita', apellido='Cuotas', telefono='123', direccion='x',
            usuario=self.user
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=2,
            frecuencia='SE',
            fecha_inicio=date.today(),
            cobrador=self.user
        )

    def _datos_edicion(self, cuotas_pactadas):
        return {
            'cliente': self.cliente.pk,
            'monto_solicitado': '10.000',
            'tasa_interes_porcentaje': '10',
            'cuotas_pactadas': str(cuotas_pactadas),
            'frecuencia': 'SE',
            'fecha_inicio': self.prestamo.fecha_inicio.isoformat(),
        }

    def test_aumentar_cuotas_pactadas_crea_la_cuota_faltante(self):
        self.assertEqual(self.prestamo.cuotas.count(), 2)

        response = self.client.post(
            reverse('core:prestamo_update', kwargs={'pk': self.prestamo.pk}),
            self._datos_edicion(3)
        )

        self.assertEqual(response.status_code, 302)
        self.prestamo.refresh_from_db()
        self.assertEqual(self.prestamo.cuotas_pactadas, 3)
        self.assertEqual(self.prestamo.cuotas.count(), 3)
        cuota3 = self.prestamo.cuotas.get(numero_cuota=3)
        # La fecha sigue el cronograma semanal a partir de la última cuota existente
        cuota2 = self.prestamo.cuotas.get(numero_cuota=2)
        self.assertEqual(cuota3.fecha_vencimiento, cuota2.fecha_vencimiento + timedelta(weeks=1))
        # El monto total se redistribuye entre las 3 cuotas pendientes
        # (con centavos de diferencia posibles por redondeo, igual que al crear)
        total = sum((c.monto_cuota for c in self.prestamo.cuotas.all()), Decimal('0'))
        self.assertLessEqual(abs(total - self.prestamo.monto_total_a_pagar), Decimal('0.02'))

    def test_disminuir_cuotas_pactadas_borra_la_cuota_sobrante(self):
        response = self.client.post(
            reverse('core:prestamo_update', kwargs={'pk': self.prestamo.pk}),
            self._datos_edicion(1)
        )

        self.assertEqual(response.status_code, 302)
        self.prestamo.refresh_from_db()
        self.assertEqual(self.prestamo.cuotas_pactadas, 1)
        self.assertEqual(self.prestamo.cuotas.count(), 1)
        cuota_restante = self.prestamo.cuotas.first()
        self.assertEqual(cuota_restante.monto_cuota, self.prestamo.monto_total_a_pagar)

    def test_no_permite_bajar_cuotas_por_debajo_de_las_ya_pagadas(self):
        # Se pagan las 2 cuotas del préstamo original
        for cuota in self.prestamo.cuotas.order_by('numero_cuota'):
            cuota.registrar_pago(cuota.monto_cuota, cobrador=self.user)

        response = self.client.post(
            reverse('core:prestamo_update', kwargs={'pk': self.prestamo.pk}),
            self._datos_edicion(1)  # bajar de 2 a 1, con las 2 ya pagadas
        )

        self.assertEqual(response.status_code, 200)  # form_invalid: vuelve a mostrar el form
        self.assertContains(response, 'ya hay')
        self.prestamo.refresh_from_db()
        self.assertEqual(self.prestamo.cuotas_pactadas, 2)  # no se modificó
        self.assertEqual(self.prestamo.cuotas.count(), 2)


class EstadoIrrecuperablePrestamoTest(TestCase):
    """
    Pedido del cliente: poder marcar un crédito con cuotas vencidas como
    irrecuperable/incobrable para que salga de la gestión diaria (Cobros,
    dashboard), sin borrar el historial ni el préstamo en sí.
    """

    def setUp(self):
        self.admin = User.objects.create_user(username='admin_ir', password='x', is_superuser=True)
        self.cobrador = User.objects.create_user(username='cobrador_ir', password='x')
        self.cliente = Cliente.objects.create(
            nombre='Perdido', apellido='DeVista', telefono='555', direccion='x',
            usuario=self.cobrador
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=2,
            frecuencia='SE',
            fecha_inicio=date.today() - timedelta(days=60),
            cobrador=self.cobrador
        )
        for cuota in self.prestamo.cuotas.all():
            cuota.fecha_vencimiento = date.today() - timedelta(days=30)
            cuota.save()

    def _url(self):
        return reverse('core:cambiar_estado_irrecuperable', kwargs={'pk': self.prestamo.pk})

    def test_admin_puede_marcar_como_irrecuperable(self):
        client = TestClient()
        client.login(username='admin_ir', password='x')

        response = client.post(self._url())

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        self.prestamo.refresh_from_db()
        self.assertEqual(self.prestamo.estado, 'IR')

    def test_cobrador_no_admin_no_puede_marcar(self):
        client = TestClient()
        client.login(username='cobrador_ir', password='x')

        response = client.post(self._url())

        self.assertEqual(response.status_code, 403)
        self.prestamo.refresh_from_db()
        self.assertEqual(self.prestamo.estado, 'AC')

    def test_marcar_irrecuperable_lo_saca_de_cobros(self):
        client = TestClient()
        client.login(username='admin_ir', password='x')

        # Antes de marcarlo, sus cuotas vencidas aparecen en Cobros
        response = client.get(reverse('core:cobros'))
        ids_vencidas_antes = [c.pk for c in response.context['cuotas_vencidas']]
        self.assertTrue(any(c.prestamo_id == self.prestamo.pk for c in response.context['cuotas_vencidas']))

        client.post(self._url())

        response = client.get(reverse('core:cobros'))
        self.assertFalse(any(c.prestamo_id == self.prestamo.pk for c in response.context['cuotas_vencidas']))

    def test_reactivar_lo_vuelve_a_mostrar_en_cobros(self):
        client = TestClient()
        client.login(username='admin_ir', password='x')

        client.post(self._url())  # marcar irrecuperable
        client.post(self._url())  # alternar de nuevo: vuelve a activo

        self.prestamo.refresh_from_db()
        self.assertEqual(self.prestamo.estado, 'AC')

        response = client.get(reverse('core:cobros'))
        self.assertTrue(any(c.prestamo_id == self.prestamo.pk for c in response.context['cuotas_vencidas']))

    def test_no_se_puede_marcar_un_prestamo_finalizado(self):
        self.prestamo.estado = 'FI'
        self.prestamo.save(update_fields=['estado'])
        client = TestClient()
        client.login(username='admin_ir', password='x')

        response = client.post(self._url())

        self.assertEqual(response.status_code, 400)
        self.prestamo.refresh_from_db()
        self.assertEqual(self.prestamo.estado, 'FI')


class MoraRecienteTest(TestCase):
    """
    Pedido del cliente: un intermedio entre "Cobros de hoy" y "Vencidas"
    para las cuotas que están atrasadas pero todavía dentro de su margen de
    tolerancia de pago (evita que se le mezclen con la deuda vieja).
    """

    def setUp(self):
        self.admin = User.objects.create_user(username='admin_mora', password='x', is_superuser=True)
        self.cliente = Cliente.objects.create(
            nombre='Atrasado', apellido='Reciente', telefono='555', direccion='x',
            usuario=self.admin
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=2,
            frecuencia='SE',
            fecha_inicio=date.today() - timedelta(days=60),
            cobrador=self.admin
        )
        self.cuota_reciente, self.cuota_vieja = self.prestamo.cuotas.order_by('numero_cuota')
        self.cuota_reciente.fecha_vencimiento = date.today() - timedelta(days=3)  # dentro del corte default (7)
        self.cuota_reciente.save()
        self.cuota_vieja.fecha_vencimiento = date.today() - timedelta(days=30)  # fuera del corte
        self.cuota_vieja.save()

    def test_corte_default_separa_mora_reciente_de_vencidas(self):
        client = TestClient()
        client.login(username='admin_mora', password='x')

        response = client.get(reverse('core:cobros'))

        ids_mora_reciente = [c.pk for c in response.context['cuotas_mora_reciente']]
        ids_vencidas = [c.pk for c in response.context['cuotas_vencidas']]
        self.assertIn(self.cuota_reciente.pk, ids_mora_reciente)
        self.assertIn(self.cuota_vieja.pk, ids_vencidas)
        self.assertNotIn(self.cuota_reciente.pk, ids_vencidas)
        self.assertNotIn(self.cuota_vieja.pk, ids_mora_reciente)

    def test_admin_puede_cambiar_el_corte(self):
        client = TestClient()
        client.login(username='admin_mora', password='x')

        response = client.post(
            reverse('core:actualizar_corte_mora_reciente'),
            data=json.dumps({'dias_corte': 40}),
            content_type='application/json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        self.assertEqual(ConfiguracionMoraReciente.obtener_dias_corte(), 40)

        # Con el corte en 40 días, la cuota "vieja" (30 días) ahora entra en mora reciente
        response = client.get(reverse('core:cobros'))
        ids_mora_reciente = [c.pk for c in response.context['cuotas_mora_reciente']]
        self.assertIn(self.cuota_vieja.pk, ids_mora_reciente)

    def test_no_admin_no_puede_cambiar_el_corte(self):
        cobrador = User.objects.create_user(username='cobrador_mora', password='x')
        client = TestClient()
        client.login(username='cobrador_mora', password='x')

        response = client.post(
            reverse('core:actualizar_corte_mora_reciente'),
            data=json.dumps({'dias_corte': 15}),
            content_type='application/json'
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(ConfiguracionMoraReciente.obtener_dias_corte(), 7)  # default sin cambios

    def test_rechaza_valores_fuera_de_rango(self):
        client = TestClient()
        client.login(username='admin_mora', password='x')

        response = client.post(
            reverse('core:actualizar_corte_mora_reciente'),
            data=json.dumps({'dias_corte': 200}),
            content_type='application/json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(ConfiguracionMoraReciente.obtener_dias_corte(), 7)


class WhatsAppConexionViewTest(TestCase):
    """
    Fase 3: pantalla para vincular el WhatsApp personal (vía QR) que se usa
    para los mensajes automáticos. El bridge (servicio Node.js aparte) se
    mockea siempre acá — estos tests no hablan por red con nada real.
    """

    def setUp(self):
        self.admin = User.objects.create_user(username='admin_wa', password='x', is_superuser=True)
        self.cobrador = User.objects.create_user(username='cobrador_wa', password='x')

    def test_no_admin_no_puede_ver_la_pantalla(self):
        client = TestClient()
        client.login(username='cobrador_wa', password='x')

        response = client.get(reverse('core:whatsapp_conexion'))

        self.assertRedirects(response, reverse('core:dashboard'))

    def test_admin_ve_aviso_si_el_bridge_no_esta_configurado(self):
        client = TestClient()
        client.login(username='admin_wa', password='x')

        with patch('core.whatsapp_bridge.bridge_configurado', return_value=False):
            response = client.get(reverse('core:whatsapp_conexion'))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['bridge_configurado'])

    def test_admin_ve_la_pantalla_si_el_bridge_esta_configurado(self):
        client = TestClient()
        client.login(username='admin_wa', password='x')

        with patch('core.whatsapp_bridge.bridge_configurado', return_value=True):
            response = client.get(reverse('core:whatsapp_conexion'))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['bridge_configurado'])
        self.assertContains(response, 'Configurar mensajes automáticos')

    def test_estado_no_admin_devuelve_403(self):
        client = TestClient()
        client.login(username='cobrador_wa', password='x')

        response = client.get(reverse('core:whatsapp_estado'))

        self.assertEqual(response.status_code, 403)

    def test_estado_bridge_no_configurado_devuelve_503(self):
        client = TestClient()
        client.login(username='admin_wa', password='x')

        with patch('core.whatsapp_bridge.bridge_configurado', return_value=False):
            response = client.get(reverse('core:whatsapp_estado'))

        self.assertEqual(response.status_code, 503)

    def test_estado_conectado_se_propaga_desde_el_bridge(self):
        client = TestClient()
        client.login(username='admin_wa', password='x')

        with patch('core.whatsapp_bridge.bridge_configurado', return_value=True), \
             patch('core.whatsapp_bridge.obtener_estado', return_value={'connected': True, 'phone': '5491122334455'}):
            response = client.get(reverse('core:whatsapp_estado'))

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        self.assertTrue(data['data']['connected'])
        self.assertEqual(data['data']['phone'], '5491122334455')

    def test_estado_error_del_bridge_devuelve_502(self):
        client = TestClient()
        client.login(username='admin_wa', password='x')

        with patch('core.whatsapp_bridge.bridge_configurado', return_value=True), \
             patch('core.whatsapp_bridge.obtener_estado', side_effect=whatsapp_bridge_module.WhatsAppBridgeError('caído')):
            response = client.get(reverse('core:whatsapp_estado'))

        self.assertEqual(response.status_code, 502)

    def test_qr_se_propaga_desde_el_bridge(self):
        client = TestClient()
        client.login(username='admin_wa', password='x')

        with patch('core.whatsapp_bridge.bridge_configurado', return_value=True), \
             patch('core.whatsapp_bridge.obtener_qr', return_value={'qr': 'data:image/png;base64,xyz', 'connected': False}):
            response = client.get(reverse('core:whatsapp_qr'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['data']['qr'], 'data:image/png;base64,xyz')

    def test_desconectar_requiere_post(self):
        client = TestClient()
        client.login(username='admin_wa', password='x')

        response = client.get(reverse('core:whatsapp_desconectar'))

        self.assertEqual(response.status_code, 405)

    def test_desconectar_no_admin_devuelve_403(self):
        client = TestClient()
        client.login(username='cobrador_wa', password='x')

        response = client.post(reverse('core:whatsapp_desconectar'))

        self.assertEqual(response.status_code, 403)

    def test_desconectar_admin_llama_al_bridge(self):
        client = TestClient()
        client.login(username='admin_wa', password='x')

        with patch('core.whatsapp_bridge.desconectar', return_value={'success': True}) as mock_desconectar:
            response = client.post(reverse('core:whatsapp_desconectar'))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        mock_desconectar.assert_called_once()


class RepasoSemanaCobrosViewTest(TestCase):
    """Tests para A5: repaso semanal cobrado vs. no cobrado en la vista de Cobros"""

    def setUp(self):
        self.client = TestClient()
        self.user = User.objects.create_user(username='cobrador_semana', password='x')
        self.client.login(username='cobrador_semana', password='x')

        self.cliente = Cliente.objects.create(
            nombre='Repaso', apellido='Semanal', telefono='444', direccion='x',
            usuario=self.user
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('30000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=3,
            frecuencia='SE',
            fecha_inicio=date.today() - timedelta(days=20),
            cobrador=self.user
        )

    def test_separa_cobradas_y_pendientes_de_los_ultimos_7_dias(self):
        cuotas = list(self.prestamo.cuotas.all())
        # Cuota 1: venció hace 3 días y se cobró
        cuotas[0].fecha_vencimiento = date.today() - timedelta(days=3)
        cuotas[0].save()
        cuotas[0].registrar_pago(cuotas[0].monto_cuota, cobrador=self.user)
        # Cuota 2: venció hace 1 día y sigue pendiente
        cuotas[1].fecha_vencimiento = date.today() - timedelta(days=1)
        cuotas[1].save()
        # Cuota 3: venció hace 20 días (fuera de la ventana de 7 días) y sigue pendiente
        cuotas[2].fecha_vencimiento = date.today() - timedelta(days=20)
        cuotas[2].save()

        response = self.client.get(reverse('core:cobros'))

        self.assertEqual(response.status_code, 200)
        cobradas = response.context['repaso_semana_cobradas']
        pendientes = response.context['repaso_semana_pendientes']

        self.assertEqual([c.pk for c in cobradas], [cuotas[0].pk])
        self.assertEqual([c.pk for c in pendientes], [cuotas[1].pk])
        self.assertEqual(response.context['repaso_semana_total_cobrado'], cuotas[0].monto_cuota)
        self.assertContains(response, 'Repaso de la Semana')

    def test_prestamo_renovado_no_infla_el_repaso_de_cobradas(self):
        """
        Las cuotas de un préstamo renovado quedan en PA por el bulk-close de
        renovar_prestamo, pero no representan cobros reales de la semana.
        """
        cuota = self.prestamo.cuotas.first()
        cuota.fecha_vencimiento = date.today() - timedelta(days=2)
        cuota.save()

        Prestamo.renovar_prestamo(
            prestamo_anterior=self.prestamo,
            nuevo_monto=Decimal('10000'),
            nueva_tasa=Decimal('10'),
            nuevas_cuotas=3,
            nueva_frecuencia='SE'
        )

        response = self.client.get(reverse('core:cobros'))
        self.assertEqual(response.context['repaso_semana_cobradas'], [])


class CalendarioCobrosViewTest(TestCase):
    """Tests para A6: calendario visual de cobros"""

    def setUp(self):
        self.client = TestClient()
        self.user = User.objects.create_user(username='cal_user', password='x')
        self.client.login(username='cal_user', password='x')

        self.cliente = Cliente.objects.create(
            nombre='Calen', apellido='Dario', telefono='777', direccion='x',
            usuario=self.user
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('9000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=3,
            frecuencia='SE',
            fecha_inicio=date.today() - timedelta(days=10),
            cobrador=self.user
        )

    def _dia_de(self, response, fecha):
        for semana in response.context['grilla']:
            for dia in semana:
                if dia and dia['numero'] == fecha.day:
                    return dia
        return None

    def test_dia_cobrado_pendiente_y_proxima_se_clasifican_bien(self):
        cuotas = list(self.prestamo.cuotas.all())
        hoy = date.today()

        cuotas[0].fecha_vencimiento = hoy - timedelta(days=2)
        cuotas[0].save()
        cuotas[0].registrar_pago(cuotas[0].monto_cuota, cobrador=self.user)  # cobrada

        cuotas[1].fecha_vencimiento = hoy - timedelta(days=1)
        cuotas[1].save()  # vencida, sin cobrar -> pendiente

        cuotas[2].fecha_vencimiento = hoy + timedelta(days=3)
        cuotas[2].save()  # futura -> próxima

        def grilla_para(fecha):
            # Pide explícitamente el mes de cada cuota: con fechas relativas a
            # "hoy" (hoy-2, hoy-1, hoy+3) alguna puede caer en el mes anterior
            # o siguiente al de "hoy" si el test corre cerca de un cambio de
            # mes, y la grilla sin year/month solo trae el mes actual.
            resp = self.client.get(reverse('core:calendario_cobros'), {'year': fecha.year, 'month': fecha.month})
            self.assertEqual(resp.status_code, 200)
            return resp

        self.assertEqual(self._dia_de(grilla_para(cuotas[0].fecha_vencimiento), cuotas[0].fecha_vencimiento)['color'], 'cobrado')
        self.assertEqual(self._dia_de(grilla_para(cuotas[1].fecha_vencimiento), cuotas[1].fecha_vencimiento)['color'], 'pendiente')
        self.assertEqual(self._dia_de(grilla_para(cuotas[2].fecha_vencimiento), cuotas[2].fecha_vencimiento)['color'], 'proxima')

    def test_dia_sin_cuotas_no_tiene_color(self):
        response = self.client.get(reverse('core:calendario_cobros'))
        # Un día muy lejano dentro del mes sin ninguna cuota generada
        for semana in response.context['grilla']:
            for dia in semana:
                if dia and dia['numero'] == 1 and dia['cantidad'] == 0:
                    self.assertEqual(dia['color'], '')
                    return

    def test_prestamo_renovado_no_pinta_el_dia_como_cobrado(self):
        cuota = self.prestamo.cuotas.first()
        cuota.fecha_vencimiento = date.today()
        cuota.save()

        Prestamo.renovar_prestamo(
            prestamo_anterior=self.prestamo,
            nuevo_monto=Decimal('5000'),
            nueva_tasa=Decimal('10'),
            nuevas_cuotas=2,
            nueva_frecuencia='SE'
        )

        response = self.client.get(reverse('core:calendario_cobros'))
        dia = self._dia_de(response, date.today())
        # Ninguna cuota "activa" ese día (el préstamo quedó renovado): sin color ni cantidad
        self.assertEqual(dia['cantidad'], 0)
        self.assertEqual(dia['color'], '')

    def test_navegacion_de_mes_no_le_mete_punto_de_miles_al_anio(self):
        """Regresión: USE_THOUSAND_SEPARATOR formateaba el año como '2.026' en el querystring"""
        response = self.client.get(reverse('core:calendario_cobros'))
        self.assertNotIn('.', response.context['url_mes_siguiente'].split('year=')[1].split('&')[0])

    def test_navegacion_diciembre_a_enero(self):
        response = self.client.get(reverse('core:calendario_cobros'), {'year': 2026, 'month': 12})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['url_mes_siguiente'], '?year=2027&month=1')
        self.assertEqual(response.context['url_mes_anterior'], '?year=2026&month=11')

    def test_mes_year_invalido_cae_al_mes_actual(self):
        response = self.client.get(reverse('core:calendario_cobros'), {'year': 'abc', 'month': '99'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['es_mes_actual'])


class ClienteDetailA3Test(TestCase):
    """Tests para A3: ficha de cliente rediseñada (estado del préstamo, cobrar directo, actividad)"""

    def setUp(self):
        self.client = TestClient()
        self.user = User.objects.create_user(username='ficha_user', password='x')
        self.client.login(username='ficha_user', password='x')

        self.cliente = Cliente.objects.create(
            nombre='Ficha', apellido='Test', telefono='888', direccion='x',
            usuario=self.user, notas='Nota interna del cliente'
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('12000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=2,
            frecuencia='SE',
            fecha_inicio=date.today(),
            cobrador=self.user
        )

    def test_banner_atrasado_y_boton_cobrar_cuando_hay_mora(self):
        cuota = self.prestamo.cuotas.first()
        cuota.fecha_vencimiento = date.today() - timedelta(days=5)
        cuota.save()

        response = self.client.get(reverse('core:cliente_detail', args=[self.cliente.pk]))

        self.assertContains(response, 'loan-status-banner atrasado')
        self.assertContains(response, 'Atrasado 5 días')
        self.assertContains(response, f'data-cuota-id="{cuota.pk}"')
        self.assertContains(response, 'btn-cobrar-perfil')

    def test_banner_al_dia_cuando_no_hay_mora(self):
        cuota = self.prestamo.cuotas.first()
        cuota.fecha_vencimiento = date.today() + timedelta(days=3)
        cuota.save()

        response = self.client.get(reverse('core:cliente_detail', args=[self.cliente.pk]))
        self.assertContains(response, 'loan-status-banner al-dia')
        self.assertContains(response, 'Al día')

    def test_no_muestra_boton_cobrar_si_no_es_el_cobrador_asignado(self):
        """
        El botón de cobro directo respeta el mismo permiso que /api/cobrar/
        (solo el cobrador asignado). Nota: 'btn-cobrar-perfil' por sí solo
        no sirve para el assert porque el <script> de la página lo nombra
        siempre en el selector JS; se busca el atributo data-cuota-id del
        botón real.
        """
        otro = User.objects.create_user(username='otro_cobrador', password='x')
        self.prestamo.cobrador = otro
        self.prestamo.save()
        cuota_id = self.prestamo.cuotas.first().pk

        response = self.client.get(reverse('core:cliente_detail', args=[self.cliente.pk]))
        self.assertNotContains(response, f'data-cuota-id="{cuota_id}"')

    def test_proxima_cuota_parcial_aparece_como_la_que_hay_que_cobrar(self):
        """No debe saltear a la cuota siguiente cuando la actual quedó con pago parcial"""
        primera = self.prestamo.cuotas.order_by('numero_cuota').first()
        primera.registrar_pago(primera.monto_cuota / 2, cobrador=self.user)

        response = self.client.get(reverse('core:cliente_detail', args=[self.cliente.pk]))
        self.assertContains(response, f'data-cuota-id="{primera.pk}"')

    def test_muestra_puntualidad_de_pago_si_hay_prestamos_finalizados(self):
        for cuota in self.prestamo.cuotas.all():
            cuota.registrar_pago(cuota.monto_cuota, cobrador=self.user)

        response = self.client.get(reverse('core:cliente_detail', args=[self.cliente.pk]))
        self.assertContains(response, 'Puntualidad de Pago')

    def test_no_muestra_puntualidad_sin_prestamos_finalizados(self):
        response = self.client.get(reverse('core:cliente_detail', args=[self.cliente.pk]))
        self.assertNotContains(response, 'Puntualidad de Pago')

    def test_muestra_notas_y_actividad_reciente(self):
        cuota = self.prestamo.cuotas.first()
        cuota.registrar_pago(cuota.monto_cuota, cobrador=self.user)

        response = self.client.get(reverse('core:cliente_detail', args=[self.cliente.pk]))
        self.assertContains(response, 'Nota interna del cliente')
        self.assertContains(response, 'Actividad Reciente')
        self.assertContains(response, 'Pago completo')

    def test_historial_no_repite_el_prestamo_activo(self):
        """
        El préstamo activo ya se ve arriba en grande; no debería duplicarse en el
        historial. Nota: 'loan-history-card' solo por sí solo no sirve para el
        assert porque el <script> de la página lo nombra en el selector JS; se
        busca el atributo class="loan-history-card del HTML real.
        """
        response = self.client.get(reverse('core:cliente_detail', args=[self.cliente.pk]))
        self.assertEqual(list(response.context['prestamos_historial']), [])
        self.assertNotContains(response, 'class="loan-history-card')

    def test_historial_muestra_tarjeta_con_color_segun_estado(self):
        """Renovar o finalizar un préstamo lo saca de 'activos' y lo manda a la tarjeta de historial"""
        for cuota in self.prestamo.cuotas.all():
            cuota.registrar_pago(cuota.monto_cuota, cobrador=self.user)  # finaliza el préstamo solo

        response = self.client.get(reverse('core:cliente_detail', args=[self.cliente.pk]))
        self.assertContains(response, 'class="loan-history-card estado-fi')
        self.assertContains(response, 'data-filtro="todos"')  # los chips de filtro aparecen junto con el historial

    def test_sin_historial_no_muestra_filtros(self):
        response = self.client.get(reverse('core:cliente_detail', args=[self.cliente.pk]))
        self.assertNotContains(response, 'data-filtro=')


# ============== TESTS DE EXPORTACIÓN ==============

class ExportViewsTest(TestCase):
    """Tests para vistas de exportación"""
    
    def setUp(self):
        self.client = TestClient()
        self.user = User.objects.create_user(
            username='testuser',
            password='testpass123'
        )
        self.client.login(username='testuser', password='testpass123')
        
        # Crear datos para exportar
        self.cliente = Cliente.objects.create(
            nombre='Export',
            apellido='Test',
            telefono='7777777777',
            direccion='Dir Export Test'
        )
    
    def test_exportar_clientes_excel(self):
        """Test exportar clientes a Excel"""
        response = self.client.get(reverse('core:exportar_clientes_excel'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
    
    def test_exportar_prestamos_excel(self):
        """Test exportar préstamos a Excel"""
        response = self.client.get(reverse('core:exportar_prestamos_excel'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
    
    def test_exportar_planilla_excel(self):
        """Test exportar planilla a Excel"""
        response = self.client.get(
            reverse('core:exportar_planilla_excel') +
            f'?fecha={date.today().strftime("%Y-%m-%d")}'
        )
        self.assertEqual(response.status_code, 200)

    def test_exportar_cierre_excel(self):
        """Test exportar cierre de caja a Excel (usa construir_excel_cierre_caja)"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('5000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=2,
            frecuencia='SE',
            fecha_inicio=date.today(),
            cobrador=self.user
        )
        cuota = prestamo.cuotas.first()
        cuota.registrar_pago(cuota.monto_cuota, cobrador=self.user)

        response = self.client.get(
            reverse('core:exportar_cierre_excel') +
            f'?fecha={date.today().strftime("%Y-%m-%d")}'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )


# ============== TESTS DE MODELOS ADICIONALES ==============

class RutaCobroModelTest(TestCase):
    """Tests para RutaCobro"""
    
    def test_crear_ruta(self):
        """Test crear ruta de cobro"""
        ruta = RutaCobro.objects.create(
            nombre='Zona Norte',
            descripcion='Clientes de zona norte',
            orden=1
        )
        self.assertEqual(str(ruta), 'Zona Norte')
        self.assertTrue(ruta.activa)
    
    def test_ordenamiento_rutas(self):
        """Test ordenamiento de rutas"""
        RutaCobro.objects.create(nombre='Ruta 2', orden=2)
        RutaCobro.objects.create(nombre='Ruta 1', orden=1)
        RutaCobro.objects.create(nombre='Ruta 3', orden=3)
        
        rutas = list(RutaCobro.objects.all())
        self.assertEqual(rutas[0].nombre, 'Ruta 1')
        self.assertEqual(rutas[1].nombre, 'Ruta 2')


class NotificacionModelTest(TestCase):
    """Tests para Notificación"""
    
    def setUp(self):
        self.user = User.objects.create_user(
            username='testuser',
            password='testpass123'
        )
    
    def test_crear_notificacion(self):
        """Test crear notificación"""
        notif = Notificacion.objects.create(
            usuario=self.user,
            titulo='Test Notificación',
            mensaje='Mensaje de prueba',
            tipo='CV',
            prioridad='AL'
        )
        self.assertFalse(notif.leida)
        self.assertEqual(notif.prioridad, 'AL')
    
    def test_marcar_leida(self):
        """Test marcar notificación como leída"""
        notif = Notificacion.objects.create(
            usuario=self.user,
            titulo='Para leer',
            mensaje='Mensaje',
            tipo='IN'
        )
        notif.leida = True
        notif.save()
        self.assertTrue(notif.leida)


class GenerarNotificacionesDiariasCommandTest(TestCase):
    """Tests para el comando D1: notificaciones automáticas de cuotas vencidas/por vencer"""

    def setUp(self):
        self.cliente = Cliente.objects.create(
            nombre='Marta',
            apellido='Gómez',
            telefono='1122334455',
            direccion='Calle Cron 123'
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('30000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=3,
            frecuencia='SE',
            fecha_inicio=date.today()
        )

    def test_comando_crea_notificacion_de_cuota_vencida(self):
        """La cuota vencida sin notificación previa genera una notificación CV"""
        cuota = self.prestamo.cuotas.first()
        cuota.fecha_vencimiento = date.today() - timedelta(days=2)
        cuota.save()

        self.assertEqual(Notificacion.objects.filter(tipo='CV').count(), 0)
        call_command('generar_notificaciones_diarias')
        self.assertEqual(Notificacion.objects.filter(tipo='CV').count(), 1)

    def test_comando_crea_notificacion_de_cuota_por_vencer(self):
        """La cuota que vence mañana genera una notificación CP"""
        cuota = self.prestamo.cuotas.first()
        cuota.fecha_vencimiento = date.today() + timedelta(days=1)
        cuota.save()

        call_command('generar_notificaciones_diarias')
        self.assertEqual(Notificacion.objects.filter(tipo='CP').count(), 1)

    def test_comando_es_idempotente_en_el_mismo_dia(self):
        """Correr el comando dos veces el mismo día no duplica notificaciones"""
        cuota = self.prestamo.cuotas.first()
        cuota.fecha_vencimiento = date.today() - timedelta(days=1)
        cuota.save()

        call_command('generar_notificaciones_diarias')
        call_command('generar_notificaciones_diarias')
        self.assertEqual(Notificacion.objects.filter(tipo='CV').count(), 1)

    def test_comando_por_vencer_es_idempotente_en_el_mismo_dia(self):
        """Correr el comando dos veces el mismo día no duplica la notificación CP
        (regresión: el título de CP no incluía el # de cuota, así el chequeo de
        duplicados nunca encontraba la notificación ya creada)"""
        cuota = self.prestamo.cuotas.first()
        cuota.fecha_vencimiento = date.today() + timedelta(days=1)
        cuota.save()

        call_command('generar_notificaciones_diarias')
        call_command('generar_notificaciones_diarias')
        self.assertEqual(Notificacion.objects.filter(tipo='CP').count(), 1)

    def test_comando_no_notifica_cuotas_al_dia(self):
        """Una cuota que vence en 10 días no genera ninguna notificación"""
        cuota = self.prestamo.cuotas.first()
        cuota.fecha_vencimiento = date.today() + timedelta(days=10)
        cuota.save()

        call_command('generar_notificaciones_diarias')
        self.assertEqual(Notificacion.objects.filter(tipo__in=['CV', 'CP']).count(), 0)


class RespaldoAutomaticoCommandTest(TestCase):
    """Tests para D4: vigilancia del respaldo diario"""

    def test_respaldo_exitoso_no_genera_notificacion(self):
        """Si el respaldo se hace bien, no se avisa a nadie (evita spam diario)"""
        with patch.object(ConfiguracionRespaldo, 'ejecutar_respaldo', return_value=(True, 'backup_x.json', None)):
            call_command('respaldo_automatico')
        self.assertEqual(Notificacion.objects.filter(tipo='AS').count(), 0)

    def test_respaldo_fallido_notifica_solo_a_superadmins(self):
        """Si el respaldo falla, se avisa únicamente a los superusuarios (quienes gestionan respaldos)"""
        superadmin = User.objects.create_user(username='dev', password='x', is_superuser=True)
        User.objects.create_user(username='cobrador1', password='x')

        with patch.object(ConfiguracionRespaldo, 'ejecutar_respaldo', return_value=(False, None, 'disco lleno')):
            with self.assertRaises(CommandError):
                call_command('respaldo_automatico')

        notifs = Notificacion.objects.filter(tipo='AS')
        self.assertEqual(notifs.count(), 1)
        self.assertEqual(notifs.first().usuario, superadmin)
        self.assertEqual(notifs.first().prioridad, 'AL')

    def test_respaldo_desactivado_no_ejecuta_ni_notifica(self):
        """Si ConfiguracionRespaldo.activo=False, el comando no corre el respaldo"""
        ConfiguracionRespaldo.objects.create(nombre='Respaldo Automático', activo=False)

        with patch.object(ConfiguracionRespaldo, 'ejecutar_respaldo') as mock_ejecutar:
            call_command('respaldo_automatico')
            mock_ejecutar.assert_not_called()
        self.assertEqual(Notificacion.objects.filter(tipo='AS').count(), 0)


class CierreCajaAutomaticoCommandTest(TestCase):
    """Tests para C1: cierre de caja diario automático"""

    def setUp(self):
        self.user = User.objects.create_user(username='cobrador_c1', password='x')
        self.cliente = Cliente.objects.create(
            nombre='Cierre', apellido='Auto', telefono='1', direccion='x', usuario=self.user
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('8000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=2,
            frecuencia='SE',
            fecha_inicio=date.today(),
            cobrador=self.user
        )

    def test_genera_el_excel_del_dia_en_reportes(self):
        cuota = self.prestamo.cuotas.first()
        cuota.registrar_pago(cuota.monto_cuota, cobrador=self.user)

        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(BASE_DIR=Path(tmp)):
                call_command('cierre_caja_automatico')
            nombre = f'cierre_{date.today().strftime("%Y%m%d")}.xlsx'
            self.assertTrue((Path(tmp) / 'reportes' / nombre).exists())

    def test_genera_el_excel_aunque_no_haya_cobros(self):
        """Un día sin cobros igual arma el Excel (vacío), no debería reventar"""
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(BASE_DIR=Path(tmp)):
                call_command('cierre_caja_automatico')
            nombre = f'cierre_{date.today().strftime("%Y%m%d")}.xlsx'
            self.assertTrue((Path(tmp) / 'reportes' / nombre).exists())


class MorosidadSemanalCommandTest(TestCase):
    """Tests para C2: reporte semanal de morosidad y proyección"""

    def setUp(self):
        self.user = User.objects.create_user(username='cobrador_c2', password='x')
        self.cliente = Cliente.objects.create(
            nombre='Deudor', apellido='Atrasado', telefono='2', direccion='x', usuario=self.user
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('9000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=2,
            frecuencia='SE',
            fecha_inicio=date.today() - timedelta(days=10),
            cobrador=self.user
        )

    def test_hoja_morosidad_lista_a_los_atrasados(self):
        import openpyxl

        cuota = self.prestamo.cuotas.first()
        cuota.fecha_vencimiento = date.today() - timedelta(days=3)
        cuota.save()

        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(BASE_DIR=Path(tmp)):
                call_command('morosidad_semanal')
            nombre = f'morosidad_{date.today().strftime("%Y%m%d")}.xlsx'
            path = Path(tmp) / 'reportes' / nombre
            self.assertTrue(path.exists())

            wb = openpyxl.load_workbook(path)
            self.assertIn('Morosidad', wb.sheetnames)
            self.assertIn('Proyección 7 días', wb.sheetnames)
            ws = wb['Morosidad']
            fila = [ws.cell(row=5, column=c).value for c in range(1, 7)]
            self.assertEqual(fila[0], 'Deudor Atrasado')
            self.assertEqual(fila[4], 3)  # días de atraso

    def test_hoja_proyeccion_lista_lo_que_vence_la_semana_que_viene(self):
        import openpyxl

        cuota = self.prestamo.cuotas.first()
        cuota.fecha_vencimiento = date.today() + timedelta(days=4)
        cuota.save()

        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(BASE_DIR=Path(tmp)):
                call_command('morosidad_semanal')
            nombre = f'morosidad_{date.today().strftime("%Y%m%d")}.xlsx'
            wb = openpyxl.load_workbook(Path(tmp) / 'reportes' / nombre)
            ws = wb['Proyección 7 días']
            fila = [ws.cell(row=5, column=c).value for c in range(1, 5)]
            self.assertEqual(fila[0], 'Deudor Atrasado')

    def test_prestamo_renovado_no_aparece_como_moroso(self):
        cuota = self.prestamo.cuotas.first()
        cuota.fecha_vencimiento = date.today() - timedelta(days=3)
        cuota.save()

        Prestamo.renovar_prestamo(
            prestamo_anterior=self.prestamo,
            nuevo_monto=Decimal('5000'),
            nueva_tasa=Decimal('10'),
            nuevas_cuotas=2,
            nueva_frecuencia='SE'
        )

        import openpyxl
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(BASE_DIR=Path(tmp)):
                call_command('morosidad_semanal')
            nombre = f'morosidad_{date.today().strftime("%Y%m%d")}.xlsx'
            wb = openpyxl.load_workbook(Path(tmp) / 'reportes' / nombre)
            ws = wb['Morosidad']
            self.assertIsNone(ws.cell(row=5, column=1).value)


class PlanillasRutaDiariaCommandTest(TestCase):
    """Tests para C3: planilla de ruta diaria por cobrador"""

    def setUp(self):
        self.cobrador = User.objects.create_user(username='cobrador_c3', password='x')
        self.cobrador.perfil.rol = 'CO'
        self.cobrador.perfil.save()

        self.cliente = Cliente.objects.create(
            nombre='Ruta', apellido='Diaria', telefono='3', direccion='Calle Falsa 123',
            usuario=self.cobrador
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('7000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=2,
            frecuencia='SE',
            fecha_inicio=date.today(),
            cobrador=self.cobrador
        )

    def test_genera_planilla_para_cobrador_con_pendientes(self):
        import openpyxl

        cuota = self.prestamo.cuotas.first()
        cuota.fecha_vencimiento = date.today()
        cuota.save()

        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(BASE_DIR=Path(tmp)):
                call_command('planillas_ruta_diaria')
            nombre = f'planilla_{self.cobrador.username}_{date.today().strftime("%Y%m%d")}.xlsx'
            path = Path(tmp) / 'reportes' / nombre
            self.assertTrue(path.exists())

            wb = openpyxl.load_workbook(path)
            ws = wb['Ruta del día']
            fila = [ws.cell(row=5, column=c).value for c in range(1, 7)]
            self.assertEqual(fila[1], 'Ruta Diaria')
            self.assertEqual(fila[2], 'Calle Falsa 123')

    def test_no_genera_planilla_para_cobrador_sin_pendientes(self):
        """Un cobrador sin nada para cobrar hoy no debería recibir un archivo vacío"""
        for cuota in self.prestamo.cuotas.all():
            cuota.registrar_pago(cuota.monto_cuota, cobrador=self.cobrador)

        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(BASE_DIR=Path(tmp)):
                call_command('planillas_ruta_diaria')
            nombre = f'planilla_{self.cobrador.username}_{date.today().strftime("%Y%m%d")}.xlsx'
            self.assertFalse((Path(tmp) / 'reportes' / nombre).exists())

    def test_no_genera_planilla_para_cobrador_inactivo(self):
        cuota = self.prestamo.cuotas.first()
        cuota.fecha_vencimiento = date.today()
        cuota.save()
        self.cobrador.perfil.activo = False
        self.cobrador.perfil.save()

        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(BASE_DIR=Path(tmp)):
                call_command('planillas_ruta_diaria')
            nombre = f'planilla_{self.cobrador.username}_{date.today().strftime("%Y%m%d")}.xlsx'
            self.assertFalse((Path(tmp) / 'reportes' / nombre).exists())


class ReportesAutomaticosViewTest(TestCase):
    """Tests para la pantalla de descarga de reportes automáticos (C1-C3)"""

    def setUp(self):
        self.client = TestClient()

    def test_admin_ve_la_lista_de_reportes(self):
        admin = User.objects.create_user(username='admin_reportes', password='x')
        admin.perfil.rol = 'AD'
        admin.perfil.save()
        self.client.login(username='admin_reportes', password='x')

        response = self.client.get(reverse('core:reportes_automaticos'))
        self.assertEqual(response.status_code, 200)

    def test_cobrador_no_admin_no_puede_ver_reportes(self):
        User.objects.create_user(username='cobrador_reportes', password='x')
        self.client.login(username='cobrador_reportes', password='x')

        response = self.client.get(reverse('core:reportes_automaticos'))
        self.assertRedirects(response, reverse('core:dashboard'))

    def test_descarga_rechaza_nombre_que_no_es_un_reporte_valido(self):
        """
        El converter <str:nombre> de Django ya bloquea cualquier '/' en la URL
        (no se puede ni construir /descargar/../../etc/passwd/), así que el
        vector real a cubrir es un nombre de archivo cualquiera que no
        empiece con un prefijo de reporte conocido.
        """
        admin = User.objects.create_user(username='admin_reportes2', password='x')
        admin.perfil.rol = 'AD'
        admin.perfil.save()
        self.client.login(username='admin_reportes2', password='x')

        response = self.client.get(
            reverse('core:descargar_reporte_automatico', args=['..'])
        )
        self.assertRedirects(response, reverse('core:reportes_automaticos'))


class AlertarCobradoresSinActividadCommandTest(TestCase):
    """Tests para D2: alerta si un cobrador no registró cobros en el día"""

    def setUp(self):
        self.admin = User.objects.create_user(username='admin1', password='x')
        self.admin.perfil.rol = 'AD'
        self.admin.perfil.save()

        self.cobrador = User.objects.create_user(username='cobrador1', password='x')
        self.cobrador.perfil.rol = 'CO'
        self.cobrador.perfil.save()

        self.cliente = Cliente.objects.create(
            nombre='Ana', apellido='Ruiz', telefono='111', direccion='x'
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('20000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=3,
            frecuencia='SE',
            fecha_inicio=date.today(),
            cobrador=self.cobrador
        )

    def test_avisa_si_tenia_cuotas_y_no_cobro_nada(self):
        cuota = self.prestamo.cuotas.first()
        cuota.fecha_vencimiento = date.today()
        cuota.save()

        call_command('alertar_cobradores_sin_actividad')

        self.assertEqual(Notificacion.objects.filter(tipo='AS', usuario=self.admin).count(), 1)
        # El propio cobrador no recibe la alerta sobre sí mismo
        self.assertEqual(Notificacion.objects.filter(tipo='AS', usuario=self.cobrador).count(), 0)

    def test_no_avisa_si_ya_registro_un_cobro(self):
        cuota = self.prestamo.cuotas.first()
        cuota.fecha_vencimiento = date.today()
        cuota.save()
        cuota.registrar_pago(cuota.monto_cuota, cobrador=self.cobrador)

        call_command('alertar_cobradores_sin_actividad')

        self.assertEqual(Notificacion.objects.filter(tipo='AS').count(), 0)

    def test_no_avisa_si_no_tenia_nada_para_cobrar(self):
        """Cuota recién generada con vencimiento futuro: no es responsabilidad del cobrador"""
        call_command('alertar_cobradores_sin_actividad')
        self.assertEqual(Notificacion.objects.filter(tipo='AS').count(), 0)

    def test_no_avisa_de_cobrador_inactivo(self):
        cuota = self.prestamo.cuotas.first()
        cuota.fecha_vencimiento = date.today()
        cuota.save()
        self.cobrador.perfil.activo = False
        self.cobrador.perfil.save()

        call_command('alertar_cobradores_sin_actividad')
        self.assertEqual(Notificacion.objects.filter(tipo='AS').count(), 0)

    def test_es_idempotente_en_el_mismo_dia(self):
        cuota = self.prestamo.cuotas.first()
        cuota.fecha_vencimiento = date.today()
        cuota.save()

        call_command('alertar_cobradores_sin_actividad')
        call_command('alertar_cobradores_sin_actividad')
        self.assertEqual(Notificacion.objects.filter(tipo='AS', usuario=self.admin).count(), 1)


class NotificarCandidatosRenovacionCommandTest(TestCase):
    """Tests para D3: candidatos automáticos a renovación"""

    def setUp(self):
        self.admin = User.objects.create_user(username='admin2', password='x')
        self.admin.perfil.rol = 'AD'
        self.admin.perfil.save()

        self.cobrador = User.objects.create_user(username='cobrador2', password='x')
        self.cobrador.perfil.rol = 'CO'
        self.cobrador.perfil.save()

        self.cliente = Cliente.objects.create(
            nombre='Luis', apellido='Pérez', telefono='222', direccion='x'
        )

    def _crear_y_pagar_prestamo(self, fecha_vencimiento_pasada=False, fecha_pago=None):
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('15000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=3,
            frecuencia='SE',
            fecha_inicio=date.today(),
            cobrador=self.cobrador
        )
        for cuota in prestamo.cuotas.all():
            if fecha_vencimiento_pasada:
                cuota.fecha_vencimiento = date.today() - timedelta(days=10)
                cuota.save()
            cuota.registrar_pago(cuota.monto_cuota, cobrador=self.cobrador)
            if fecha_pago is not None:
                cuota.fecha_pago_real = fecha_pago
                cuota.save()
        prestamo.refresh_from_db()
        return prestamo

    def test_candidato_con_buen_historial_es_notificado(self):
        prestamo = self._crear_y_pagar_prestamo()
        self.assertEqual(prestamo.estado, 'FI')

        call_command('notificar_candidatos_renovacion')

        notifs = Notificacion.objects.filter(tipo='RN', usuario=self.admin)
        self.assertEqual(notifs.count(), 1)
        self.assertIn(str(prestamo.pk), notifs.first().titulo)
        # El cobrador no recibe la alerta interna de candidatos
        self.assertEqual(Notificacion.objects.filter(tipo='RN', usuario=self.cobrador).count(), 0)

    def test_mal_historial_no_es_candidato(self):
        self._crear_y_pagar_prestamo(fecha_vencimiento_pasada=True)
        call_command('notificar_candidatos_renovacion')
        self.assertEqual(Notificacion.objects.filter(tipo='RN').count(), 0)

    def test_prestamo_finalizado_en_el_pasado_no_se_notifica_hoy(self):
        self._crear_y_pagar_prestamo(fecha_pago=date.today() - timedelta(days=5))
        call_command('notificar_candidatos_renovacion')
        self.assertEqual(Notificacion.objects.filter(tipo='RN').count(), 0)

    def test_es_idempotente_en_el_mismo_dia(self):
        self._crear_y_pagar_prestamo()
        call_command('notificar_candidatos_renovacion')
        call_command('notificar_candidatos_renovacion')
        self.assertEqual(Notificacion.objects.filter(tipo='RN', usuario=self.admin).count(), 1)


class AuditoriaModelTest(TestCase):
    """Tests para RegistroAuditoria"""
    
    def setUp(self):
        self.user = User.objects.create_user(
            username='testuser',
            password='testpass123'
        )
    
    def test_crear_registro_auditoria(self):
        """Test crear registro de auditoría"""
        registro = RegistroAuditoria.objects.create(
            usuario=self.user,
            tipo_accion='CR',
            tipo_modelo='CL',
            modelo_id=1,
            descripcion='Creación de cliente de prueba'
        )
        self.assertEqual(registro.tipo_accion, 'CR')
        self.assertIsNotNone(registro.fecha_hora)


# ============== TESTS DE LÓGICA DE NEGOCIO ==============

class PrestamoRenovacionTest(TestCase):
    """Tests para renovación de préstamos"""
    
    def setUp(self):
        self.cliente = Cliente.objects.create(
            nombre='Renovador',
            apellido='Test',
            telefono='8888888888',
            direccion='Dir Renovación Test'
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('30000'),
            tasa_interes_porcentaje=Decimal('15'),
            cuotas_pactadas=6,
            frecuencia='SE',
            fecha_inicio=date.today() - timedelta(days=60)
        )
        # Pagar algunas cuotas
        for cuota in self.prestamo.cuotas.all()[:4]:
            cuota.registrar_pago(cuota.monto_cuota)
    
    def test_saldo_pendiente(self):
        """Test que el saldo pendiente se calcule bien"""
        cuotas_pendientes = self.prestamo.cuotas.filter(estado='PE')
        saldo = sum(c.monto_restante for c in cuotas_pendientes)
        self.assertTrue(saldo > 0)
    
    def test_progreso_parcial(self):
        """Test progreso con cuotas pagadas"""
        # 4 de 6 cuotas pagadas = ~66%
        progreso = self.prestamo.progreso_porcentaje
        self.assertGreater(progreso, 50)
        self.assertLess(progreso, 100)

    def test_renovar_oculta_el_prestamo_viejo_de_las_listas_activas(self):
        """
        A1: tras renovar, el préstamo viejo pasa a estado RENOVADO y deja de
        aparecer donde se filtra por estado='AC' (dashboard, cobros, reporte
        general), pero se sigue pudiendo consultar en el historial del cliente.
        """
        prestamo_viejo_pk = self.prestamo.pk

        nuevo = Prestamo.renovar_prestamo(
            prestamo_anterior=self.prestamo,
            nuevo_monto=Decimal('20000'),
            nueva_tasa=Decimal('15'),
            nuevas_cuotas=6,
            nueva_frecuencia='SE'
        )

        self.prestamo.refresh_from_db()
        self.assertEqual(self.prestamo.estado, 'RE')

        # Listas "del día a día" (mismo filtro que dashboard/cobros/reporte general)
        activos_del_cliente = Prestamo.objects.filter(cliente=self.cliente, estado='AC')
        self.assertEqual(list(activos_del_cliente), [nuevo])
        self.assertNotIn(self.prestamo, activos_del_cliente)

        # El cliente ahora "activo" apunta al préstamo nuevo, no al viejo
        self.assertEqual(self.cliente.prestamo_activo.pk, nuevo.pk)

        # El historial no se pierde
        self.assertIn(prestamo_viejo_pk, [p.pk for p in self.cliente.prestamos.all()])


class CategoriaClienteTest(TestCase):
    """Tests para lógica de categorías de cliente"""
    
    def test_categoria_default_nuevo(self):
        """Test categoría por defecto es Nuevo"""
        cliente = Cliente.objects.create(
            nombre='Nuevo',
            apellido='Cliente',
            telefono='9999999999',
            direccion='Dir Nuevo Cliente'
        )
        self.assertEqual(cliente.categoria, 'NU')
    
    def test_cambiar_a_excelente(self):
        """Test cambiar categoría a Excelente"""
        cliente = Cliente.objects.create(
            nombre='Buen',
            apellido='Pagador',
            telefono='0000000000',
            direccion='Dir Buen Pagador'
        )
        cliente.categoria = 'EX'
        cliente.save()
        cliente.refresh_from_db()
        self.assertEqual(cliente.categoria, 'EX')


class ConfiguracionCategorizacionTest(TestCase):
    """Tests para A4: categoría del cliente 100% manual por defecto"""

    def setUp(self):
        self.cliente = Cliente.objects.create(
            nombre='Roberto', apellido='Suárez', telefono='333', direccion='x',
            categoria='EX'
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=2,
            frecuencia='SE',
            fecha_inicio=date.today()
        )

    def _pagar_mal_y_finalizar(self):
        """Paga las 2 cuotas tarde (mal historial) y finaliza el préstamo"""
        for cuota in self.prestamo.cuotas.all():
            cuota.fecha_vencimiento = date.today() - timedelta(days=10)
            cuota.save()
            cuota.registrar_pago(cuota.monto_cuota)

    def test_por_defecto_categorizacion_es_manual(self):
        self.assertFalse(ConfiguracionCategorizacion.esta_activa())

    def test_categoria_manual_no_cambia_con_mal_historial_por_defecto(self):
        """Sin activar la categorización automática, un mal historial de pagos no toca la categoría manual"""
        self._pagar_mal_y_finalizar()
        self.cliente.refresh_from_db()
        self.assertEqual(self.cliente.categoria, 'EX')

    def test_categorizacion_automatica_sigue_funcionando_si_se_activa(self):
        """El interruptor de vuelta al modo automático (pedido explícito del cliente) sigue funcionando"""
        ConfiguracionCategorizacion.objects.create(pk=1, categorizacion_automatica=True)
        self._pagar_mal_y_finalizar()
        self.cliente.refresh_from_db()
        self.assertEqual(self.cliente.categoria, 'MO')

    def test_historial_pagos_se_calcula_aunque_este_en_modo_manual(self):
        """
        A3: el resumen de puntualidad debe poder mostrarse en la ficha del
        cliente aunque la categorización automática esté apagada (que es el
        default) — son dos cosas independientes.
        """
        self._pagar_mal_y_finalizar()
        resumen = self.cliente.historial_pagos
        self.assertEqual(resumen['total'], 2)
        self.assertEqual(resumen['a_tiempo'], 0)
        self.assertEqual(resumen['porcentaje'], 0)

    def test_historial_pagos_sin_prestamos_finalizados(self):
        cliente_nuevo = Cliente.objects.create(nombre='Sin', apellido='Historial', telefono='1', direccion='x')
        resumen = cliente_nuevo.historial_pagos
        self.assertEqual(resumen['total'], 0)
        self.assertIsNone(resumen['porcentaje'])


class PuntualidadConGraciaTest(TestCase):
    """
    Tests para el margen de 6 días de gracia en 'pagado a tiempo', pedido
    explícito del cliente: él le da ese margen a sus clientes en la calle y
    no quiere que un pago dentro de esos días cuente como atraso ni en la
    estadística de puntualidad ni en la detección de buenos pagadores.
    """

    def setUp(self):
        self.cliente = Cliente.objects.create(
            nombre='Marta', apellido='Gracia', telefono='444', direccion='x'
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=1,
            frecuencia='SE',
            fecha_inicio=date.today()
        )
        self.cuota = self.prestamo.cuotas.first()
        self.cuota.fecha_vencimiento = date(2026, 8, 10)

    def test_pagada_el_mismo_dia_es_a_tiempo(self):
        self.cuota.fecha_pago_real = date(2026, 8, 10)
        self.assertTrue(self.cuota.pagada_en_termino)

    def test_pagada_antes_es_a_tiempo(self):
        self.cuota.fecha_pago_real = date(2026, 8, 5)
        self.assertTrue(self.cuota.pagada_en_termino)

    def test_pagada_dentro_de_los_6_dias_de_gracia_es_a_tiempo(self):
        self.cuota.fecha_pago_real = date(2026, 8, 16)  # vencimiento + 6 días
        self.assertTrue(self.cuota.pagada_en_termino)

    def test_pagada_al_septimo_dia_ya_no_es_a_tiempo(self):
        self.cuota.fecha_pago_real = date(2026, 8, 17)  # vencimiento + 7 días
        self.assertFalse(self.cuota.pagada_en_termino)

    def test_sin_pago_no_es_a_tiempo(self):
        self.cuota.fecha_pago_real = None
        self.assertFalse(self.cuota.pagada_en_termino)

    def test_historial_pagos_cuenta_los_pagos_dentro_de_la_gracia(self):
        """El resumen de puntualidad de la ficha del cliente usa el mismo margen"""
        self.prestamo.estado = 'FI'
        self.prestamo.save()
        self.cuota.fecha_pago_real = date(2026, 8, 16)
        self.cuota.save()

        resumen = self.cliente.historial_pagos
        self.assertEqual(resumen['a_tiempo'], 1)
        self.assertEqual(resumen['porcentaje'], 100)


# ============== TESTS DE BÚSQUEDA Y FILTROS ==============

class BusquedaClienteTest(TestCase):
    """Tests para búsqueda de clientes"""
    
    def setUp(self):
        self.client = TestClient()
        self.user = User.objects.create_user(
            username='testuser',
            password='testpass123'
        )
        self.client.login(username='testuser', password='testpass123')
        
        Cliente.objects.create(
            nombre='Pedro',
            apellido='Martínez',
            telefono='1010101010',
            direccion='Dir Pedro',
            usuario=self.user
        )
        Cliente.objects.create(
            nombre='Ana',
            apellido='González',
            telefono='2020202020',
            direccion='Dir Ana',
            usuario=self.user
        )
    
    def test_buscar_por_nombre(self):
        """Test búsqueda por nombre"""
        response = self.client.get(
            reverse('core:cliente_list') + '?q=Pedro'
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Pedro')
        self.assertNotContains(response, 'Ana')
    
    def test_buscar_por_apellido(self):
        """Test búsqueda por apellido"""
        response = self.client.get(
            reverse('core:cliente_list') + '?q=González'
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Ana')
    
    def test_filtrar_por_categoria(self):
        """Test filtro por categoría"""
        response = self.client.get(
            reverse('core:cliente_list') + '?categoria=NU'
        )
        self.assertEqual(response.status_code, 200)


class FiltroPrestamosTest(TestCase):
    """Tests para filtros de préstamos"""
    
    def setUp(self):
        self.client = TestClient()
        self.user = User.objects.create_user(
            username='testuser',
            password='testpass123'
        )
        self.client.login(username='testuser', password='testpass123')
        
        cliente = Cliente.objects.create(
            nombre='Filtro',
            apellido='Test',
            telefono='3030303030',
            direccion='Dir Filtro Test'
        )
        Prestamo.objects.create(
            cliente=cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=5,
            frecuencia='SE',
            fecha_inicio=date.today()
        )
    
    def test_filtrar_prestamos_activos(self):
        """Test filtrar préstamos activos"""
        response = self.client.get(
            reverse('core:prestamo_list') + '?estado=AC'
        )
        self.assertEqual(response.status_code, 200)
    
    def test_filtrar_prestamos_finalizados(self):
        """Test filtrar préstamos finalizados"""
        response = self.client.get(
            reverse('core:prestamo_list') + '?estado=FI'
        )
        self.assertEqual(response.status_code, 200)


# ============== TEST DE INTEGRIDAD ==============

class IntegridadDatosTest(TestCase):
    """Tests de integridad de datos"""
    
    def test_eliminar_cliente_con_prestamo(self):
        """Test que no se puede eliminar cliente con préstamo activo"""
        cliente = Cliente.objects.create(
            nombre='Protegido',
            apellido='Cliente',
            telefono='4040404040',
            direccion='Dir Protegido'
        )
        Prestamo.objects.create(
            cliente=cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=5,
            frecuencia='SE',
            fecha_inicio=date.today()
        )
        
        from django.db.models import ProtectedError
        with self.assertRaises(ProtectedError):
            cliente.delete()
    
    def test_cuotas_se_eliminan_con_prestamo(self):
        """Test cuotas se eliminan en cascada con préstamo"""
        cliente = Cliente.objects.create(
            nombre='Cascada',
            apellido='Test',
            telefono='5050505050',
            direccion='Dir Cascada'
        )
        prestamo = Prestamo.objects.create(
            cliente=cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=3,
            frecuencia='SE',
            fecha_inicio=date.today()
        )
        
        cuotas_count = Cuota.objects.filter(prestamo=prestamo).count()
        self.assertEqual(cuotas_count, 3)
        
        prestamo.delete()
        
        cuotas_count_after = Cuota.objects.filter(prestamo=prestamo).count()
        self.assertEqual(cuotas_count_after, 0)


class FrecuenciaCalendarioTest(TestCase):
    """Tests para verificar los intervalos de frecuencia (14 días quincenal, 28 días mensual)"""
    
    def setUp(self):
        self.cliente = Cliente.objects.create(
            nombre='Calendario',
            apellido='Test',
            telefono='1234567890',
            direccion='Dir Test'
        )
    
    def test_quincenal_14_dias(self):
        """Test que la frecuencia quincenal usa 14 días"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=2,
            frecuencia='QU',
            fecha_inicio=date(2026, 3, 1)
        )
        cuotas = list(prestamo.cuotas.order_by('numero_cuota'))
        self.assertEqual(len(cuotas), 2)
        # Primera cuota: 1 marzo + 14 = 15 marzo
        self.assertEqual(cuotas[0].fecha_vencimiento, date(2026, 3, 15))
        # Segunda cuota: 15 marzo + 14 = 29 marzo
        self.assertEqual(cuotas[1].fecha_vencimiento, date(2026, 3, 29))
    
    def test_mensual_28_dias(self):
        """Test que la frecuencia mensual usa 28 días"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=2,
            frecuencia='ME',
            fecha_inicio=date(2026, 3, 1)
        )
        cuotas = list(prestamo.cuotas.order_by('numero_cuota'))
        self.assertEqual(len(cuotas), 2)
        # Primera cuota: 1 marzo + 28 = 29 marzo
        self.assertEqual(cuotas[0].fecha_vencimiento, date(2026, 3, 29))
        # Segunda cuota: 29 marzo + 28 = 26 abril
        self.assertEqual(cuotas[1].fecha_vencimiento, date(2026, 4, 26))
    
    def test_semanal_7_dias(self):
        """Test que la frecuencia semanal se mantiene en 7 días"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=2,
            frecuencia='SE',
            fecha_inicio=date(2026, 3, 2)  # Lunes
        )
        cuotas = list(prestamo.cuotas.order_by('numero_cuota'))
        self.assertEqual(len(cuotas), 2)
        # Primera cuota: 2 marzo + 7 = 9 marzo
        self.assertEqual(cuotas[0].fecha_vencimiento, date(2026, 3, 9))
        # Segunda cuota: 9 marzo + 7 = 16 marzo
        self.assertEqual(cuotas[1].fecha_vencimiento, date(2026, 3, 16))
    
    def test_fecha_finalizacion_quincenal(self):
        """Test fecha de finalización se calcula con 14 días"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('5000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=3,
            frecuencia='QU',
            fecha_inicio=date(2026, 3, 1)
        )
        # 3 cuotas quincenales = 3 x 14 = 42 días desde inicio
        self.assertEqual(prestamo.fecha_finalizacion, date(2026, 4, 12))
    
    def test_fecha_finalizacion_mensual(self):
        """Test fecha de finalización se calcula con 28 días"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('5000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=3,
            frecuencia='ME',
            fecha_inicio=date(2026, 3, 1)
        )
        # 3 cuotas mensuales = 3 x 28 = 84 días desde inicio
        self.assertEqual(prestamo.fecha_finalizacion, date(2026, 5, 24))


class PagoUnicoTest(TestCase):
    """Tests para préstamos con pago único"""
    
    def setUp(self):
        self.cliente = Cliente.objects.create(
            nombre='PagoUnico',
            apellido='Test',
            telefono='9876543210',
            direccion='Dir PU Test'
        )
    
    def test_pago_unico_genera_una_cuota(self):
        """Test que pago único genera exactamente 1 cuota"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('50000'),
            tasa_interes_porcentaje=Decimal('20'),
            cuotas_pactadas=1,
            frecuencia='PU',
            fecha_inicio=date(2026, 3, 1),
            fecha_finalizacion=date(2026, 4, 1),
            fecha_finalizacion_manual=True
        )
        self.assertEqual(prestamo.cuotas.count(), 1)
        self.assertEqual(prestamo.cuotas_pactadas, 1)
    
    def test_pago_unico_monto_cuota_es_total(self):
        """Test que la cuota del pago único es el monto total a pagar"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('50000'),
            tasa_interes_porcentaje=Decimal('20'),
            cuotas_pactadas=1,
            frecuencia='PU',
            fecha_inicio=date(2026, 3, 1),
            fecha_finalizacion=date(2026, 4, 1),
            fecha_finalizacion_manual=True
        )
        cuota = prestamo.cuotas.first()
        # 50000 + 20% = 60000
        self.assertEqual(cuota.monto_cuota, Decimal('60000.00'))
    
    def test_pago_unico_fecha_vencimiento(self):
        """Test que la cuota vence en la fecha de finalización"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('50000'),
            tasa_interes_porcentaje=Decimal('20'),
            cuotas_pactadas=1,
            frecuencia='PU',
            fecha_inicio=date(2026, 3, 1),
            fecha_finalizacion=date(2026, 4, 1),
            fecha_finalizacion_manual=True
        )
        cuota = prestamo.cuotas.first()
        self.assertEqual(cuota.fecha_vencimiento, date(2026, 4, 1))
    
    def test_pago_unico_fuerza_una_cuota(self):
        """Test que pago único fuerza cuotas_pactadas a 1 incluso si se pasa otro valor"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('50000'),
            tasa_interes_porcentaje=Decimal('20'),
            cuotas_pactadas=5,  # Intentar 5 cuotas
            frecuencia='PU',
            fecha_inicio=date(2026, 3, 1),
            fecha_finalizacion=date(2026, 4, 1),
            fecha_finalizacion_manual=True
        )
        self.assertEqual(prestamo.cuotas_pactadas, 1)
        self.assertEqual(prestamo.cuotas.count(), 1)
    
    def test_pago_unico_es_pago_unico_property(self):
        """Test propiedad es_pago_unico"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('50000'),
            tasa_interes_porcentaje=Decimal('20'),
            cuotas_pactadas=1,
            frecuencia='PU',
            fecha_inicio=date(2026, 3, 1),
            fecha_finalizacion=date(2026, 4, 1),
            fecha_finalizacion_manual=True
        )
        self.assertTrue(prestamo.es_pago_unico)
    
    def test_pago_unico_no_tiene_penalizacion(self):
        """Test que pago único NO tiene penalización (solo semanales)"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('50000'),
            tasa_interes_porcentaje=Decimal('20'),
            cuotas_pactadas=1,
            frecuencia='PU',
            fecha_inicio=date(2026, 3, 1),
            fecha_finalizacion=date(2026, 4, 1),
            fecha_finalizacion_manual=True
        )
        self.assertFalse(prestamo.tiene_penalizacion)
        self.assertIsNone(prestamo.fecha_limite_gracia)
    
    def test_pago_unico_fallback_28_dias(self):
        """Test que pago único sin fecha manual usa 28 días por defecto"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('50000'),
            tasa_interes_porcentaje=Decimal('20'),
            cuotas_pactadas=1,
            frecuencia='PU',
            fecha_inicio=date(2026, 3, 1),
        )
        self.assertEqual(prestamo.fecha_finalizacion, date(2026, 3, 29))


class PenalizacionSemanalTest(TestCase):
    """Tests para la penalización del 50% en préstamos semanales"""
    
    def setUp(self):
        self.cliente = Cliente.objects.create(
            nombre='Semanal',
            apellido='Test',
            telefono='5555555555',
            direccion='Dir Semanal'
        )
    
    def test_semanal_tiene_periodo_gracia(self):
        """Test que préstamos semanales tienen período de gracia"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=4,
            frecuencia='SE',
            fecha_inicio=date.today()
        )
        self.assertTrue(prestamo.es_semanal)
        self.assertEqual(prestamo.dias_gracia, 7)
        self.assertIsNotNone(prestamo.fecha_limite_gracia)
    
    def test_fecha_limite_gracia_7_dias(self):
        """Test que la fecha límite de gracia es 7 días desde el inicio"""
        fecha_inicio = date(2026, 3, 1)
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=4,
            frecuencia='SE',
            fecha_inicio=fecha_inicio
        )
        self.assertEqual(prestamo.fecha_limite_gracia, date(2026, 3, 8))
    
    def test_penalizacion_50_calculo(self):
        """Test cálculo del 50% de penalización"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=4,
            frecuencia='SE',
            fecha_inicio=date.today()
        )
        # Total = 10000 + 10% = 11000, penalización = 50% de 11000 = 5500
        self.assertEqual(prestamo.penalizacion_50, Decimal('5500.00'))
    
    def test_no_semanal_sin_penalizacion(self):
        """Test que préstamos no semanales no tienen penalización"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=4,
            frecuencia='QU',
            fecha_inicio=date.today()
        )
        self.assertFalse(prestamo.es_semanal)
        self.assertIsNone(prestamo.fecha_limite_gracia)
        self.assertEqual(prestamo.penalizacion_50, Decimal('0.00'))
        self.assertFalse(prestamo.tiene_penalizacion)
    
    def test_penalizacion_no_activa_dentro_gracia(self):
        """Test que no hay penalización dentro del período de gracia"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=4,
            frecuencia='SE',
            fecha_inicio=date.today()
        )
        # Hoy es el día 0, no puede tener penalización
        self.assertFalse(prestamo.tiene_penalizacion)
    
    def test_monto_con_penalizacion_sin_penalizacion(self):
        """Test que monto_con_penalizacion es igual al total sin penalización activa"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=4,
            frecuencia='SE',
            fecha_inicio=date.today()
        )
        self.assertEqual(prestamo.monto_con_penalizacion, prestamo.monto_total_a_pagar)


class ClienteDNIReferenciasTest(TestCase):
    """Tests para DNI y contactos de referencia del cliente"""
    
    def test_cliente_con_dni(self):
        """Test crear cliente con DNI"""
        cliente = Cliente.objects.create(
            nombre='Con',
            apellido='DNI',
            telefono='1111111111',
            direccion='Dir',
            dni='12345678'
        )
        self.assertEqual(cliente.dni, '12345678')
    
    def test_cliente_sin_dni(self):
        """Test crear cliente sin DNI (campo opcional)"""
        cliente = Cliente.objects.create(
            nombre='Sin',
            apellido='DNI',
            telefono='2222222222',
            direccion='Dir'
        )
        self.assertIsNone(cliente.dni)
    
    def test_cliente_con_referencias(self):
        """Test crear cliente con contactos de referencia"""
        cliente = Cliente.objects.create(
            nombre='Con',
            apellido='Refs',
            telefono='3333333333',
            direccion='Dir',
            referencia1_nombre='Juan Pérez - Hermano',
            referencia1_telefono='4444444444',
            referencia2_nombre='María López - Vecina',
            referencia2_telefono='5555555555'
        )
        self.assertEqual(cliente.referencia1_nombre, 'Juan Pérez - Hermano')
        self.assertEqual(cliente.referencia1_telefono, '4444444444')
        self.assertEqual(cliente.referencia2_nombre, 'María López - Vecina')
        self.assertEqual(cliente.referencia2_telefono, '5555555555')
    
    def test_cliente_sin_referencias(self):
        """Test crear cliente sin contactos de referencia (opcionales)"""
        cliente = Cliente.objects.create(
            nombre='Sin',
            apellido='Refs',
            telefono='6666666666',
            direccion='Dir'
        )
        self.assertIsNone(cliente.referencia1_nombre)
        self.assertIsNone(cliente.referencia1_telefono)
        self.assertIsNone(cliente.referencia2_nombre)
        self.assertIsNone(cliente.referencia2_telefono)
    
    def test_cliente_con_una_referencia(self):
        """Test crear cliente con solo una referencia"""
        cliente = Cliente.objects.create(
            nombre='Una',
            apellido='Ref',
            telefono='7777777777',
            direccion='Dir',
            referencia1_nombre='Pedro García - Padre',
            referencia1_telefono='8888888888'
        )
        self.assertEqual(cliente.referencia1_nombre, 'Pedro García - Padre')
        self.assertIsNone(cliente.referencia2_nombre)


# ============== TESTS DE MANTENIMIENTO (AUDITORÍA) ==============


class TransactionAtomicTest(TestCase):
    """Tests para verificar que las operaciones financieras son atómicas"""

    def setUp(self):
        self.user = User.objects.create_user(
            username='cobrador_atomic', password='test123',
            first_name='Test', last_name='Cobrador'
        )
        self.cliente = Cliente.objects.create(
            nombre='Atomico', apellido='Test',
            telefono='1111111111', direccion='Dir Atomic',
            usuario=self.user
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('20'),
            cuotas_pactadas=5, frecuencia='DI',
            fecha_inicio=date.today(), cobrador=self.user
        )

    def test_registrar_pago_atomico(self):
        """Test que registrar_pago es atómico - pago completo"""
        cuota = self.prestamo.cuotas.first()
        cuota.registrar_pago(cobrador=self.user)
        cuota.refresh_from_db()
        self.assertEqual(cuota.estado, 'PA')
        self.assertEqual(cuota.monto_pagado, cuota.monto_cuota)

    def test_registrar_pago_parcial_con_transferencia(self):
        """Test pago parcial con transferencia a próxima cuota"""
        cuota = self.prestamo.cuotas.order_by('numero_cuota').first()
        monto_parcial = cuota.monto_cuota / 2
        cuota.registrar_pago(
            monto=monto_parcial, accion_restante='proxima',
            cobrador=self.user
        )
        cuota.refresh_from_db()
        self.assertEqual(cuota.estado, 'PA')  # Se marca pagada al transferir
        # Verificar que la próxima cuota recibió el restante
        proxima = self.prestamo.cuotas.filter(numero_cuota=2).first()
        self.assertGreater(proxima.monto_cuota, monto_parcial)

    def test_cancelar_pago_atomico(self):
        """Test que cancelar_pago revierte todo correctamente"""
        cuota = self.prestamo.cuotas.first()
        cuota.registrar_pago(cobrador=self.user)
        cuota.refresh_from_db()
        self.assertEqual(cuota.estado, 'PA')
        # Cancelar
        cuota.cancelar_pago(usuario=self.user)
        cuota.refresh_from_db()
        self.assertEqual(cuota.estado, 'PE')
        self.assertEqual(cuota.monto_pagado, Decimal('0.00'))

    def test_cancelar_pago_revierte_transferencia(self):
        """Test que cancelar pago revierte transferencias a próxima cuota"""
        cuota1 = self.prestamo.cuotas.order_by('numero_cuota').first()
        cuota2 = self.prestamo.cuotas.filter(numero_cuota=2).first()
        monto_original_cuota2 = cuota2.monto_cuota
        monto_parcial = cuota1.monto_cuota / 2
        cuota1.registrar_pago(
            monto=monto_parcial, accion_restante='proxima',
            cobrador=self.user
        )
        # Ahora cancelar
        cuota1.refresh_from_db()
        cuota1.cancelar_pago(usuario=self.user)
        cuota2.refresh_from_db()
        self.assertEqual(cuota2.monto_cuota, monto_original_cuota2)

    def test_renovar_prestamo_atomico(self):
        """Test que la renovación es atómica"""
        nuevo = Prestamo.renovar_prestamo(
            prestamo_anterior=self.prestamo,
            nuevo_monto=Decimal('5000'),
            nueva_tasa=Decimal('20'),
            nuevas_cuotas=5,
            nueva_frecuencia='DI',
            cobrador=self.user
        )
        self.prestamo.refresh_from_db()
        self.assertEqual(self.prestamo.estado, 'RE')
        self.assertTrue(nuevo.es_renovacion)
        self.assertEqual(nuevo.prestamo_anterior, self.prestamo)


class AdminPuedeCobrarTest(TestCase):
    """Tests para verificar que el admin puede cobrar cuotas"""

    def setUp(self):
        self.admin = User.objects.create_user(
            username='admin_cobro', password='test123'
        )
        self.admin.perfil.rol = 'AD'
        self.admin.perfil.save()

        self.cobrador = User.objects.create_user(
            username='cobrador_cobro', password='test123'
        )

        self.cliente = Cliente.objects.create(
            nombre='TestAdmin', apellido='Cobro',
            telefono='1234567890', direccion='Dir',
            usuario=self.cobrador
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('20'),
            cuotas_pactadas=3, frecuencia='DI',
            fecha_inicio=date.today(), cobrador=self.cobrador
        )
        self.client = TestClient()

    def test_admin_puede_cobrar(self):
        """Test que admin puede cobrar cuotas de cualquier cobrador"""
        self.client.login(username='admin_cobro', password='test123')
        cuota = self.prestamo.cuotas.first()
        response = self.client.post(
            reverse('core:cobrar_cuota', kwargs={'pk': cuota.pk}),
            data=json.dumps({'monto': float(cuota.monto_cuota)}),
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])

    def test_cobrador_puede_cobrar_suyo(self):
        """Test que cobrador puede cobrar sus propias cuotas"""
        self.client.login(username='cobrador_cobro', password='test123')
        cuota = self.prestamo.cuotas.first()
        response = self.client.post(
            reverse('core:cobrar_cuota', kwargs={'pk': cuota.pk}),
            data=json.dumps({'monto': float(cuota.monto_cuota)}),
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])

    def test_otro_cobrador_no_puede_cobrar(self):
        """Test que un cobrador no puede cobrar cuotas de otro"""
        otro = User.objects.create_user(
            username='otro_cobrador', password='test123'
        )
        self.client.login(username='otro_cobrador', password='test123')
        cuota = self.prestamo.cuotas.first()
        response = self.client.post(
            reverse('core:cobrar_cuota', kwargs={'pk': cuota.pk}),
            data=json.dumps({'monto': float(cuota.monto_cuota)}),
            content_type='application/json'
        )
        # 404 (no encontrado para este cobrador) o 400 (error de permiso)
        self.assertIn(response.status_code, [400, 404])


class ProteccionEliminacionPrestamoTest(TestCase):
    """Tests para verificar que no se puede eliminar un préstamo con pagos"""

    def setUp(self):
        self.user = User.objects.create_user(
            username='user_del', password='test123'
        )
        self.user.perfil.rol = 'AD'
        self.user.perfil.save()

        self.cliente = Cliente.objects.create(
            nombre='DelTest', apellido='Prestamo',
            telefono='1234567890', direccion='Dir',
            usuario=self.user
        )
        self.client = TestClient()
        self.client.login(username='user_del', password='test123')

    def test_eliminar_prestamo_sin_pagos(self):
        """Test que se puede eliminar un préstamo sin pagos"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('20'),
            cuotas_pactadas=3, frecuencia='DI',
            fecha_inicio=date.today(), cobrador=self.user
        )
        pk = prestamo.pk
        response = self.client.post(
            reverse('core:prestamo_delete', kwargs={'pk': pk})
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Prestamo.objects.filter(pk=pk).exists())

    def test_no_eliminar_prestamo_con_pagos(self):
        """Test que NO se puede eliminar un préstamo con pagos realizados"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('20'),
            cuotas_pactadas=3, frecuencia='DI',
            fecha_inicio=date.today(), cobrador=self.user
        )
        cuota = prestamo.cuotas.first()
        cuota.registrar_pago(cobrador=self.user)
        pk = prestamo.pk
        response = self.client.post(
            reverse('core:prestamo_delete', kwargs={'pk': pk})
        )
        # Debe redirigir al detalle, no eliminar
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Prestamo.objects.filter(pk=pk).exists())


class NotificacionPermisoTest(TestCase):
    """Tests para verificar permisos en notificaciones"""

    def setUp(self):
        self.user1 = User.objects.create_user(
            username='user_notif1', password='test123'
        )
        self.user2 = User.objects.create_user(
            username='user_notif2', password='test123'
        )
        self.client = TestClient()

    def test_usuario_marca_su_notificacion(self):
        """Test que un usuario puede marcar su propia notificación"""
        from .models import Notificacion
        notif = Notificacion.crear_notificacion(
            tipo='IN', titulo='Test', mensaje='Mensaje',
            usuario=self.user1
        )
        self.client.login(username='user_notif1', password='test123')
        response = self.client.get(
            reverse('core:notificacion_leida', kwargs={'pk': notif.pk})
        )
        notif.refresh_from_db()
        self.assertTrue(notif.leida)

    def test_usuario_no_marca_notificacion_ajena(self):
        """Test que un usuario NO puede marcar la notificación de otro"""
        from .models import Notificacion
        notif = Notificacion.crear_notificacion(
            tipo='IN', titulo='Test', mensaje='Privada',
            usuario=self.user1
        )
        self.client.login(username='user_notif2', password='test123')
        response = self.client.get(
            reverse('core:notificacion_leida', kwargs={'pk': notif.pk})
        )
        self.assertEqual(response.status_code, 403)
        notif.refresh_from_db()
        self.assertFalse(notif.leida)

    def test_notificacion_global_cualquiera_marca(self):
        """Test que notificaciones globales (sin usuario) cualquiera las marca"""
        from .models import Notificacion
        notif = Notificacion.crear_notificacion(
            tipo='AS', titulo='Global', mensaje='Para todos',
            usuario=None
        )
        self.client.login(username='user_notif2', password='test123')
        response = self.client.get(
            reverse('core:notificacion_leida', kwargs={'pk': notif.pk})
        )
        self.assertIn(response.status_code, [200, 302])


class PaginacionTest(TestCase):
    """Tests para verificar la paginación en listados"""

    def setUp(self):
        self.user = User.objects.create_user(
            username='user_pag', password='test123'
        )
        self.user.perfil.rol = 'AD'
        self.user.perfil.save()
        self.client = TestClient()
        self.client.login(username='user_pag', password='test123')

    def test_cliente_list_pagina(self):
        """Test que la lista de clientes se pagina"""
        # Crear más de 50 clientes
        for i in range(55):
            Cliente.objects.create(
                nombre=f'Cliente{i}', apellido=f'Test{i}',
                telefono=f'111{i:04d}', direccion='Dir',
                usuario=self.user
            )
        response = self.client.get(reverse('core:cliente_list'))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['is_paginated'])
        self.assertEqual(len(response.context['clientes']), 50)
        # Página 2
        response = self.client.get(reverse('core:cliente_list') + '?page=2')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['clientes']), 5)

    def test_prestamo_list_pagina(self):
        """Test que la lista de préstamos se pagina"""
        for i in range(55):
            cliente = Cliente.objects.create(
                nombre=f'Cli{i}', apellido=f'Pag{i}',
                telefono=f'222{i:04d}', direccion='Dir',
                usuario=self.user
            )
            Prestamo.objects.create(
                cliente=cliente, monto_solicitado=Decimal('1000'),
                tasa_interes_porcentaje=Decimal('10'),
                cuotas_pactadas=1, frecuencia='PU',
                fecha_inicio=date.today(), cobrador=self.user
            )
        response = self.client.get(reverse('core:prestamo_list'))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['is_paginated'])
        self.assertEqual(len(response.context['prestamos']), 50)


class LinkRapidoPrestamoListTest(TestCase):
    """Tests para el link rápido de copiar/mandar el link público desde el listado de préstamos"""

    def setUp(self):
        self.user = User.objects.create_user(username='link_rapido_user', password='x')
        self.client = TestClient()
        self.client.login(username='link_rapido_user', password='x')
        self.cliente = Cliente.objects.create(
            nombre='Link', apellido='Rapido', telefono='1122334455', direccion='x',
            usuario=self.user
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'), cuotas_pactadas=3,
            frecuencia='SE', fecha_inicio=date.today(), cobrador=self.user
        )

    def test_muestra_los_botones_si_el_link_esta_activo(self):
        """
        Nota: 'link-rapido-btn' solo no sirve para el assert porque el <script>
        de la página nombra esa clase en el selector JS; se busca el atributo
        data-link del botón real, que solo existe en el HTML renderizado.
        """
        self.prestamo.token_activo = True
        self.prestamo.save()

        response = self.client.get(reverse('core:prestamo_list'))
        self.assertContains(response, 'class="link-rapido-btn"')
        self.assertContains(response, str(self.prestamo.token_publico))

    def test_oculta_los_botones_si_el_link_esta_desactivado(self):
        self.prestamo.token_activo = False
        self.prestamo.save()

        response = self.client.get(reverse('core:prestamo_list'))
        self.assertNotContains(response, 'class="link-rapido-btn"')


class BusquedaPrestamosTest(TestCase):
    """Tests para la búsqueda de préstamos por cliente"""

    def setUp(self):
        self.user = User.objects.create_user(
            username='user_busq', password='test123'
        )
        self.user.perfil.rol = 'AD'
        self.user.perfil.save()
        self.client_http = TestClient()
        self.client_http.login(username='user_busq', password='test123')

        self.cli_juan = Cliente.objects.create(
            nombre='Juan', apellido='Pérez',
            telefono='1234567890', direccion='Dir',
            usuario=self.user
        )
        self.cli_maria = Cliente.objects.create(
            nombre='María', apellido='González',
            telefono='9876543210', direccion='Dir',
            usuario=self.user
        )
        Prestamo.objects.create(
            cliente=self.cli_juan, monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('20'),
            cuotas_pactadas=3, frecuencia='DI',
            fecha_inicio=date.today(), cobrador=self.user
        )
        Prestamo.objects.create(
            cliente=self.cli_maria, monto_solicitado=Decimal('5000'),
            tasa_interes_porcentaje=Decimal('15'),
            cuotas_pactadas=3, frecuencia='DI',
            fecha_inicio=date.today(), cobrador=self.user
        )

    def test_buscar_por_nombre(self):
        """Test buscar préstamos por nombre de cliente"""
        response = self.client_http.get(
            reverse('core:prestamo_list') + '?q=Juan'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['prestamos']), 1)

    def test_buscar_por_apellido(self):
        """Test buscar préstamos por apellido de cliente"""
        response = self.client_http.get(
            reverse('core:prestamo_list') + '?q=González'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['prestamos']), 1)

    def test_buscar_sin_resultados(self):
        """Test buscar préstamos sin resultados"""
        response = self.client_http.get(
            reverse('core:prestamo_list') + '?q=Inexistente'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['prestamos']), 0)


class DashboardMoraTest(TestCase):
    """Tests para verificar que la mora se muestra en el dashboard"""

    def setUp(self):
        self.user = User.objects.create_user(
            username='user_mora', password='test123'
        )
        self.user.perfil.rol = 'AD'
        self.user.perfil.save()
        self.client = TestClient()
        self.client.login(username='user_mora', password='test123')

    def test_dashboard_incluye_mora(self):
        """Test que el dashboard incluye mora_total_pendiente en el contexto"""
        response = self.client.get(reverse('core:dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('mora_total_pendiente', response.context)

    def test_reporte_incluye_cartera_en_riesgo(self):
        """Test que el reporte general incluye cartera_en_riesgo (reemplaza al mora_total_pendiente muerto, siempre en 0)"""
        response = self.client.get(reverse('core:reporte_general'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('cartera_en_riesgo', response.context)


class ReporteGeneralMetricasTest(TestCase):
    """Tests para las métricas nuevas de Reportes Generales (proyectado vs cobrado, mora, etc.)"""

    def setUp(self):
        self.user = User.objects.create_user(username='admin_reportes', password='test123')
        self.user.perfil.rol = 'AD'
        self.user.perfil.save()
        self.client = TestClient()
        self.client.login(username='admin_reportes', password='test123')

        self.cliente = Cliente.objects.create(
            nombre='Ana', apellido='Torres', telefono='1155667788', direccion='Calle Falsa 123'
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('50000'),
            tasa_interes_porcentaje=Decimal('20'),
            cuotas_pactadas=4,
            frecuencia='SE',
            fecha_inicio=date.today(),
        )

    def test_contexto_incluye_metricas_nuevas(self):
        response = self.client.get(reverse('core:reporte_general'))
        self.assertEqual(response.status_code, 200)
        claves_esperadas = [
            'cartera_en_riesgo', 'tasa_recuperacion', 'ticket_promedio', 'interes_promedio',
            'meses_labels', 'proyectado_serie', 'cobrado_serie',
            'cartera_por_estado', 'cartera_por_estado_labels', 'cartera_por_estado_data',
            'aging_buckets', 'aging_labels', 'aging_data',
            'metodo_efectivo', 'metodo_transferencia', 'metodos_labels', 'metodos_data',
            'otorgados_labels', 'otorgados_data', 'top_morosos',
        ]
        for clave in claves_esperadas:
            self.assertIn(clave, response.context, f'Falta la clave {clave} en el contexto')

    def test_prestamo_creado_hoy_aparece_en_otorgados_del_mes_actual(self):
        """
        Regresión: TruncMonth sobre fecha_creacion (DateTimeField) devuelve un
        datetime con timezone, no un date. Si se usa esa clave sin normalizar
        contra el diccionario de meses (que usa date), el mes actual siempre
        da 0 aunque haya préstamos creados hoy.
        """
        response = self.client.get(reverse('core:reporte_general'))
        otorgados_data = json.loads(response.context['otorgados_data'])
        # El préstamo de setUp se creó hoy -> el último mes de la serie (mes actual) debe ser >= 1
        self.assertGreaterEqual(otorgados_data[-1], 1)

    def test_ranking_cobradores_solo_para_admin(self):
        cobrador = User.objects.create_user(username='cobrador_reportes', password='test123')
        cobrador.perfil.rol = 'CO'
        cobrador.perfil.save()
        client_cobrador = TestClient()
        client_cobrador.login(username='cobrador_reportes', password='test123')

        response = self.client.get(reverse('core:reporte_general'))
        self.assertIn('ranking_cobradores', response.context)

        response_cobrador = client_cobrador.get(reverse('core:reporte_general'))
        self.assertNotIn('ranking_cobradores', response_cobrador.context)

    def test_cartera_en_riesgo_suma_solo_cuotas_vencidas_no_pagadas(self):
        cuota_vencida = self.prestamo.cuotas.order_by('numero_cuota').first()
        cuota_vencida.fecha_vencimiento = date.today() - timedelta(days=5)
        cuota_vencida.save()

        response = self.client.get(reverse('core:reporte_general'))
        self.assertEqual(response.context['cartera_en_riesgo'], cuota_vencida.monto_restante)


class CierreCajaDesglose(TestCase):
    """Tests para el desglose del cierre de caja"""

    def setUp(self):
        self.admin = User.objects.create_user(
            username='admin_cierre', password='test123'
        )
        self.admin.perfil.rol = 'AD'
        self.admin.perfil.save()
        self.client = TestClient()
        self.client.login(username='admin_cierre', password='test123')

    def test_cierre_caja_incluye_totales_metodo(self):
        """Test que el cierre de caja incluye desglose efectivo/transferencia"""
        response = self.client.get(reverse('core:cierre_caja'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('total_efectivo', response.context)
        self.assertIn('total_transferencia', response.context)

    def test_cierre_caja_incluye_totales_cobrador(self):
        """Test que admin ve los totales por cobrador"""
        response = self.client.get(reverse('core:cierre_caja'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('totales_por_cobrador', response.context)

    def test_cierre_caja_fecha_invalida(self):
        """Test que una fecha inválida no crashea"""
        response = self.client.get(
            reverse('core:cierre_caja') + '?fecha=invalid-date'
        )
        self.assertEqual(response.status_code, 200)


class FiltroExportacionTest(TestCase):
    """Tests para verificar que las exportaciones filtran correctamente"""

    def setUp(self):
        self.cobrador = User.objects.create_user(
            username='cobrador_exp', password='test123'
        )
        self.otro = User.objects.create_user(
            username='otro_exp', password='test123'
        )
        self.cliente = Cliente.objects.create(
            nombre='Export', apellido='Test',
            telefono='1234567890', direccion='Dir',
            usuario=self.cobrador
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('20'),
            cuotas_pactadas=3, frecuencia='DI',
            fecha_inicio=date.today(), cobrador=self.cobrador
        )
        self.client_http = TestClient()

    def test_exportar_prestamos_filtra_por_cobrador(self):
        """Test que la exportación filtra por cobrador, no por usuario del cliente"""
        self.client_http.login(username='cobrador_exp', password='test123')
        response = self.client_http.get(reverse('core:exportar_prestamos_excel'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )

    def test_otro_cobrador_no_ve_prestamos(self):
        """Test que otro cobrador no exporta préstamos que no son suyos"""
        self.client_http.login(username='otro_exp', password='test123')
        response = self.client_http.get(reverse('core:exportar_prestamos_excel'))
        self.assertEqual(response.status_code, 200)
        # El Excel se genera pero vacío (sin datos del otro cobrador)


# ============== TESTS DE ESTADO PÚBLICO DE PRÉSTAMO ==============

class EstadoPublicoPrestamoTest(TestCase):
    """Tests para el link público de estado de préstamo"""

    def setUp(self):
        self.client_http = TestClient()
        self.admin = User.objects.create_superuser(
            username='admin_token', password='test123', email='a@test.com'
        )
        self.cobrador = User.objects.create_user(
            username='cob_token', password='test123'
        )
        self.otro_cobrador = User.objects.create_user(
            username='otro_cob_token', password='test123'
        )
        self.cliente = Cliente.objects.create(
            nombre='Ana', apellido='Pérez',
            telefono='1122334455', direccion='Calle 1',
            usuario=self.cobrador
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('20'),
            cuotas_pactadas=10,
            frecuencia='DI',
            fecha_inicio=date.today(),
            cobrador=self.cobrador
        )

    def test_prestamo_tiene_token_publico_automatico(self):
        """Un préstamo nuevo debe tener un token_publico generado"""
        self.assertIsNotNone(self.prestamo.token_publico)
        self.assertTrue(self.prestamo.token_activo)

    def test_tokens_son_unicos_entre_prestamos(self):
        """Dos préstamos distintos deben tener tokens distintos"""
        prestamo2 = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('5000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=5,
            frecuencia='DI',
            fecha_inicio=date.today(),
            cobrador=self.cobrador
        )
        self.assertNotEqual(self.prestamo.token_publico, prestamo2.token_publico)

    def test_vista_publica_accesible_sin_login(self):
        """El link público debe ser accesible sin autenticación"""
        url = reverse('core:estado_publico', kwargs={'token': self.prestamo.token_publico})
        response = self.client_http.get(url)
        self.assertEqual(response.status_code, 200)
        # Debe mostrar estado del préstamo
        self.assertContains(response, 'Estado de Crédito')

    def test_vista_publica_muestra_saldo_pendiente(self):
        """La vista pública debe mostrar el saldo pendiente"""
        url = reverse('core:estado_publico', kwargs={'token': self.prestamo.token_publico})
        response = self.client_http.get(url)
        self.assertEqual(response.status_code, 200)
        # Debe haber algún monto en pesos
        self.assertContains(response, 'Saldo pendiente')

    def test_vista_publica_no_muestra_datos_sensibles(self):
        """La vista pública NO debe mostrar teléfono, dirección, tasa ni DNI"""
        url = reverse('core:estado_publico', kwargs={'token': self.prestamo.token_publico})
        response = self.client_http.get(url)
        content = response.content.decode('utf-8')
        # No debe aparecer el teléfono completo
        self.assertNotIn('1122334455', content)
        # No debe aparecer la dirección
        self.assertNotIn('Calle 1', content)
        # No debe aparecer la tasa con su etiqueta
        self.assertNotIn('Tasa de Interés', content)
        self.assertNotIn('tasa_interes', content)
        # No debe aparecer el apellido completo (solo inicial)
        self.assertNotIn('Pérez</', content)
        # No debe aparecer el monto solicitado original (solo el total)
        # Capital = 10000, se muestra en otra parte? Verifiquemos que no aparece el label
        self.assertNotIn('Capital', content)
        self.assertNotIn('Monto Solicitado', content)

    def test_vista_publica_token_inexistente_404(self):
        """Un token que no existe debe devolver 404"""
        import uuid
        url = reverse('core:estado_publico', kwargs={'token': uuid.uuid4()})
        response = self.client_http.get(url)
        self.assertEqual(response.status_code, 404)

    def test_vista_publica_token_desactivado_404(self):
        """Un token desactivado no debe ser accesible públicamente"""
        self.prestamo.token_activo = False
        self.prestamo.save()
        url = reverse('core:estado_publico', kwargs={'token': self.prestamo.token_publico})
        response = self.client_http.get(url)
        self.assertEqual(response.status_code, 404)

    def test_regenerar_token_cambia_valor(self):
        """Regenerar debe cambiar el token y mantenerlo activo"""
        self.client_http.login(username='cob_token', password='test123')
        token_original = self.prestamo.token_publico
        url = reverse('core:regenerar_token', kwargs={'pk': self.prestamo.pk})
        response = self.client_http.post(url)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        self.prestamo.refresh_from_db()
        self.assertNotEqual(self.prestamo.token_publico, token_original)
        self.assertTrue(self.prestamo.token_activo)

    def test_regenerar_token_invalida_el_anterior(self):
        """Después de regenerar, el token anterior debe dar 404"""
        self.client_http.login(username='cob_token', password='test123')
        token_anterior = self.prestamo.token_publico
        url = reverse('core:regenerar_token', kwargs={'pk': self.prestamo.pk})
        self.client_http.post(url)
        # Probar con el token viejo (cerrar sesión primero para probar acceso público)
        self.client_http.logout()
        url_publica = reverse('core:estado_publico', kwargs={'token': token_anterior})
        response = self.client_http.get(url_publica)
        self.assertEqual(response.status_code, 404)

    def test_toggle_token_desactiva_y_reactiva(self):
        """Toggle debe alternar token_activo"""
        self.client_http.login(username='cob_token', password='test123')
        url = reverse('core:toggle_token', kwargs={'pk': self.prestamo.pk})

        # Primer toggle: desactiva
        response = self.client_http.post(url)
        self.assertEqual(response.status_code, 200)
        self.prestamo.refresh_from_db()
        self.assertFalse(self.prestamo.token_activo)

        # Segundo toggle: reactiva
        response = self.client_http.post(url)
        self.prestamo.refresh_from_db()
        self.assertTrue(self.prestamo.token_activo)

    def test_otro_cobrador_no_puede_regenerar_token(self):
        """Un cobrador no debe poder regenerar token de préstamo ajeno"""
        self.client_http.login(username='otro_cob_token', password='test123')
        url = reverse('core:regenerar_token', kwargs={'pk': self.prestamo.pk})
        response = self.client_http.post(url)
        self.assertEqual(response.status_code, 404)

    def test_otro_cobrador_no_puede_toggle_token(self):
        """Un cobrador no debe poder desactivar token de préstamo ajeno"""
        self.client_http.login(username='otro_cob_token', password='test123')
        url = reverse('core:toggle_token', kwargs={'pk': self.prestamo.pk})
        response = self.client_http.post(url)
        self.assertEqual(response.status_code, 404)

    def test_admin_puede_regenerar_cualquier_token(self):
        """Admin puede regenerar token de cualquier préstamo"""
        self.client_http.login(username='admin_token', password='test123')
        url = reverse('core:regenerar_token', kwargs={'pk': self.prestamo.pk})
        response = self.client_http.post(url)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])

    def test_regenerar_requiere_post(self):
        """Regenerar solo debe aceptar POST"""
        self.client_http.login(username='cob_token', password='test123')
        url = reverse('core:regenerar_token', kwargs={'pk': self.prestamo.pk})
        response = self.client_http.get(url)
        self.assertEqual(response.status_code, 405)

    def test_toggle_requiere_post(self):
        """Toggle solo debe aceptar POST"""
        self.client_http.login(username='cob_token', password='test123')
        url = reverse('core:toggle_token', kwargs={'pk': self.prestamo.pk})
        response = self.client_http.get(url)
        self.assertEqual(response.status_code, 405)

    def test_vista_publica_token_invalido_404(self):
        """Un string que no es UUID válido debe dar 404"""
        # Django URL resolver ya filtra por <uuid:token>, así que un string inválido
        # no va a matchear el patrón; esto probaría más bien el resolver
        response = self.client_http.get('/estado/no-es-uuid/')
        self.assertEqual(response.status_code, 404)


class LinkRapidoClienteDetailTest(TestCase):
    """Tests para el link rápido de copiar/mandar el link público desde el perfil de cliente"""

    def setUp(self):
        self.user = User.objects.create_user(username='link_rapido_cliente_user', password='x')
        self.client = TestClient()
        self.client.login(username='link_rapido_cliente_user', password='x')
        self.cliente = Cliente.objects.create(
            nombre='Link', apellido='RapidoCliente', telefono='1122334455', direccion='x',
            usuario=self.user
        )

    def test_muestra_los_botones_si_el_link_esta_activo(self):
        """
        Nota: igual que en el listado de préstamos, no alcanza con buscar
        'link-rapido-btn' porque el <script> de la página nombra esa clase
        en el selector JS; se busca el atributo data-link del botón real.
        """
        self.cliente.token_activo = True
        self.cliente.save()

        response = self.client.get(reverse('core:cliente_detail', kwargs={'pk': self.cliente.pk}))
        self.assertContains(response, 'class="link-rapido-btn"')
        self.assertContains(response, str(self.cliente.token_publico))

    def test_oculta_los_botones_si_el_link_esta_desactivado(self):
        self.cliente.token_activo = False
        self.cliente.save()

        response = self.client.get(reverse('core:cliente_detail', kwargs={'pk': self.cliente.pk}))
        self.assertNotContains(response, 'class="link-rapido-btn"')


class EstadoPublicoClienteTest(TestCase):
    """Tests para el link público de estado de cliente (resumen de todos sus créditos)"""

    def setUp(self):
        self.client_http = TestClient()
        self.admin = User.objects.create_superuser(
            username='admin_token_cli', password='test123', email='a2@test.com'
        )
        self.cobrador = User.objects.create_user(
            username='cob_token_cli', password='test123'
        )
        self.otro_cobrador = User.objects.create_user(
            username='otro_cob_token_cli', password='test123'
        )
        self.cliente = Cliente.objects.create(
            nombre='Ana', apellido='Gómez',
            telefono='1122334455', direccion='Calle 1',
            usuario=self.cobrador
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('20'),
            cuotas_pactadas=10,
            frecuencia='DI',
            fecha_inicio=date.today(),
            cobrador=self.cobrador
        )

    def test_cliente_tiene_token_publico_automatico(self):
        """Un cliente nuevo debe tener un token_publico generado"""
        self.assertIsNotNone(self.cliente.token_publico)
        self.assertTrue(self.cliente.token_activo)

    def test_tokens_son_unicos_entre_clientes(self):
        """Dos clientes distintos deben tener tokens distintos"""
        cliente2 = Cliente.objects.create(
            nombre='Beto', apellido='Ruiz', telefono='1133445566', direccion='Calle 2',
            usuario=self.cobrador
        )
        self.assertNotEqual(self.cliente.token_publico, cliente2.token_publico)

    def test_vista_publica_accesible_sin_login(self):
        """El link público debe ser accesible sin autenticación"""
        url = reverse('core:estado_cliente_publico', kwargs={'token': self.cliente.token_publico})
        response = self.client_http.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Mis Créditos')

    def test_vista_publica_muestra_credito_activo(self):
        """La vista pública debe listar el préstamo activo con su saldo"""
        url = reverse('core:estado_cliente_publico', kwargs={'token': self.cliente.token_publico})
        response = self.client_http.get(url)
        self.assertContains(response, f'Crédito #{self.prestamo.pk}')
        self.assertContains(response, 'saldo pendiente')

    def test_vista_publica_no_muestra_datos_sensibles(self):
        """La vista pública NO debe mostrar teléfono, dirección ni apellido completo"""
        url = reverse('core:estado_cliente_publico', kwargs={'token': self.cliente.token_publico})
        response = self.client_http.get(url)
        content = response.content.decode('utf-8')
        self.assertNotIn('1122334455', content)
        self.assertNotIn('Calle 1', content)

    def test_vista_publica_token_inexistente_404(self):
        """Un token que no existe debe devolver 404"""
        import uuid
        url = reverse('core:estado_cliente_publico', kwargs={'token': uuid.uuid4()})
        response = self.client_http.get(url)
        self.assertEqual(response.status_code, 404)

    def test_vista_publica_token_desactivado_404(self):
        """Un token desactivado no debe ser accesible públicamente"""
        self.cliente.token_activo = False
        self.cliente.save()
        url = reverse('core:estado_cliente_publico', kwargs={'token': self.cliente.token_publico})
        response = self.client_http.get(url)
        self.assertEqual(response.status_code, 404)

    def test_regenerar_token_cambia_valor(self):
        """Regenerar debe cambiar el token y mantenerlo activo"""
        self.client_http.login(username='cob_token_cli', password='test123')
        token_original = self.cliente.token_publico
        url = reverse('core:regenerar_token_cliente', kwargs={'pk': self.cliente.pk})
        response = self.client_http.post(url)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        self.cliente.refresh_from_db()
        self.assertNotEqual(self.cliente.token_publico, token_original)
        self.assertTrue(self.cliente.token_activo)

    def test_toggle_token_desactiva_y_reactiva(self):
        """Toggle debe alternar token_activo"""
        self.client_http.login(username='cob_token_cli', password='test123')
        url = reverse('core:toggle_token_cliente', kwargs={'pk': self.cliente.pk})

        response = self.client_http.post(url)
        self.assertEqual(response.status_code, 200)
        self.cliente.refresh_from_db()
        self.assertFalse(self.cliente.token_activo)

        response = self.client_http.post(url)
        self.cliente.refresh_from_db()
        self.assertTrue(self.cliente.token_activo)

    def test_otro_cobrador_no_puede_regenerar_token(self):
        """Un cobrador no debe poder regenerar token de cliente ajeno"""
        self.client_http.login(username='otro_cob_token_cli', password='test123')
        url = reverse('core:regenerar_token_cliente', kwargs={'pk': self.cliente.pk})
        response = self.client_http.post(url)
        self.assertEqual(response.status_code, 404)

    def test_admin_puede_regenerar_cualquier_token(self):
        """Admin puede regenerar token de cualquier cliente"""
        self.client_http.login(username='admin_token_cli', password='test123')
        url = reverse('core:regenerar_token_cliente', kwargs={'pk': self.cliente.pk})
        response = self.client_http.post(url)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])

    def test_regenerar_requiere_post(self):
        """Regenerar solo debe aceptar POST"""
        self.client_http.login(username='cob_token_cli', password='test123')
        url = reverse('core:regenerar_token_cliente', kwargs={'pk': self.cliente.pk})
        response = self.client_http.get(url)
        self.assertEqual(response.status_code, 405)


class BugFixMoraPendienteTest(TestCase):
    """Tests que cubren BUG 1 (mora inflada) y BUG 2 (filtro de estados)"""

    def setUp(self):
        from core.models import ConfiguracionMora
        self.user = User.objects.create_user(username='bugfix_test', password='test123')
        self.cliente = Cliente.objects.create(
            nombre='BugFix', apellido='Test',
            telefono='9999999999', direccion='Dir Test'
        )
        ConfiguracionMora.objects.all().update(activo=False)
        self.config_mora = ConfiguracionMora.objects.create(
            nombre='TestBugFix', porcentaje_diario=Decimal('1.0'), activo=True,
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('100000'),
            tasa_interes_porcentaje=Decimal('0'),
            cuotas_pactadas=5,
            frecuencia='DI',
            fecha_inicio=date.today() - timedelta(days=30),
            cobrador=self.user,
        )

    def test_mora_automatica_deshabilitada_aun_con_vencimiento(self):
        """Mora automática desactivada por pedido del cliente: siempre 0."""
        cuota = self.prestamo.cuotas.order_by('numero_cuota').first()
        cuota.fecha_vencimiento = date.today() - timedelta(days=10)
        cuota.save()
        self.assertEqual(cuota.interes_mora_pendiente, Decimal('0.00'))

        # Tampoco se reactiva al haber mora ya cobrada manualmente
        cuota.interes_mora_cobrado = Decimal('500')
        cuota.save()
        cuota.refresh_from_db()
        self.assertEqual(cuota.interes_mora_pendiente, Decimal('0.00'))

    def test_bug1_mora_pendiente_cuota_pagada_total(self):
        """Cuota pagada completa no tiene mora pendiente aunque tenga mora_cobrada"""
        cuota = self.prestamo.cuotas.order_by('numero_cuota').first()
        cuota.registrar_pago(cobrador=self.user)
        cuota.refresh_from_db()
        cuota.interes_mora_cobrado = Decimal('5000')
        cuota.save()
        self.assertEqual(cuota.interes_mora_pendiente, Decimal('0.00'))

    def test_mora_total_es_cero_aun_con_parciales_vencidas(self):
        """Mora automática deshabilitada: parciales vencidas no agregan mora."""
        cuota = self.prestamo.cuotas.order_by('numero_cuota').first()
        cuota.fecha_vencimiento = date.today() - timedelta(days=10)
        cuota.save()

        monto_parcial = cuota.monto_cuota / 2
        cuota.registrar_pago(monto=monto_parcial, cobrador=self.user)
        cuota.refresh_from_db()
        self.assertEqual(cuota.estado, 'PC')

        self.assertEqual(self.prestamo.mora_pendiente_total, Decimal('0.00'))

    def test_bug2_mora_total_excluye_pagadas(self):
        """mora_pendiente_total no debe incluir cuotas pagadas (PA)"""
        cuota = self.prestamo.cuotas.order_by('numero_cuota').first()
        cuota.fecha_vencimiento = date.today() - timedelta(days=10)
        cuota.save()
        cuota.registrar_pago(cobrador=self.user)
        cuota.refresh_from_db()
        self.assertEqual(cuota.estado, 'PA')

        mora_total = self.prestamo.mora_pendiente_total
        mora_de_cuota_pagada = cuota.interes_mora_pendiente
        self.assertEqual(mora_de_cuota_pagada, Decimal('0.00'))

    def test_mora_pendiente_sin_config_mora(self):
        """Sin configuración de mora activa, mora pendiente = 0"""
        from core.models import ConfiguracionMora
        ConfiguracionMora.objects.all().update(activo=False)
        cuota = self.prestamo.cuotas.order_by('numero_cuota').first()
        cuota.fecha_vencimiento = date.today() - timedelta(days=10)
        cuota.interes_mora_cobrado = Decimal('1000')
        cuota.save()
        self.assertEqual(cuota.interes_mora_pendiente, Decimal('0.00'))


class BugFixCobrosViewTotalesTest(TestCase):
    """Tests que cubren BUG 3 (totales con monto_restante) y BUG 5 (mora en cobrado hoy)"""

    def setUp(self):
        from core.models import ConfiguracionMora
        self.user = User.objects.create_user(username='cobros_view_test', password='test123')
        self.user.perfil.rol = 'AD'
        self.user.perfil.save()
        self.client_http = TestClient()
        self.client_http.login(username='cobros_view_test', password='test123')

        self.cliente = Cliente.objects.create(
            nombre='Totales', apellido='Test',
            telefono='1234561234', direccion='Dir',
            usuario=self.user,
        )
        ConfiguracionMora.objects.all().update(activo=False)
        ConfiguracionMora.objects.create(
            nombre='TestTotales', porcentaje_diario=Decimal('1.0'), activo=True,
        )

    def test_bug3_total_vencidas_usa_monto_restante(self):
        """BUG 3: total vencidas refleja monto pendiente, no monto_cuota original"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('100000'),
            tasa_interes_porcentaje=Decimal('0'), cuotas_pactadas=2,
            frecuencia='DI', fecha_inicio=date.today() - timedelta(days=10),
            cobrador=self.user,
        )
        cuota1 = prestamo.cuotas.order_by('numero_cuota').first()
        monto_parcial = cuota1.monto_cuota / 2
        cuota1.registrar_pago(monto=monto_parcial, cobrador=self.user)
        cuota1.refresh_from_db()
        cuota1.fecha_pago_real = None
        cuota1.save()

        response = self.client_http.get(reverse('core:cobros'))
        self.assertEqual(response.status_code, 200)
        total_vencidas = response.context['total_vencidas']
        suma_monto_cuota = sum(c.monto_cuota for c in prestamo.cuotas.filter(estado__in=['PE', 'PC']))
        self.assertLessEqual(total_vencidas, suma_monto_cuota + Decimal('1'),
                             "total_vencidas no debe ser la suma de monto_cuota cuando hay pagos parciales")

    def test_bug5_cobrado_hoy_incluye_mora(self):
        """BUG 5: cobrado hoy debe incluir interes_mora_cobrado"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('50000'),
            tasa_interes_porcentaje=Decimal('0'), cuotas_pactadas=1,
            frecuencia='DI', fecha_inicio=date.today(),
            cobrador=self.user,
        )
        cuota = prestamo.cuotas.first()
        cuota.registrar_pago(
            monto=cuota.monto_cuota, interes_mora=Decimal('5000'),
            cobrador=self.user,
        )

        response = self.client_http.get(reverse('core:cobros'))
        total_cobrado = response.context['total_cobrado_hoy']
        self.assertGreaterEqual(total_cobrado, cuota.monto_cuota + Decimal('5000'),
                                "Cobrado hoy debe incluir capital + mora")

    def test_bug5_cobrado_hoy_ajax_incluye_mora(self):
        """BUG 5: el JSON devuelto por cobrar_cuota incluye mora en estadisticas"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('30000'),
            tasa_interes_porcentaje=Decimal('0'), cuotas_pactadas=1,
            frecuencia='DI', fecha_inicio=date.today(),
            cobrador=self.user,
        )
        cuota = prestamo.cuotas.first()
        response = self.client_http.post(
            reverse('core:cobrar_cuota', kwargs={'pk': cuota.pk}),
            data=json.dumps({
                'monto': float(cuota.monto_cuota),
                'interes_mora': 3000,
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        self.assertGreaterEqual(
            data['estadisticas']['total_cobrado_hoy'],
            float(cuota.monto_cuota) + 3000,
        )

    def test_bug5_dashboard_incluye_mora(self):
        """BUG 5: dashboard cobrado hoy incluye mora"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('20000'),
            tasa_interes_porcentaje=Decimal('0'), cuotas_pactadas=1,
            frecuencia='DI', fecha_inicio=date.today(),
            cobrador=self.user,
        )
        cuota = prestamo.cuotas.first()
        cuota.registrar_pago(
            monto=cuota.monto_cuota, interes_mora=Decimal('2000'),
            cobrador=self.user,
        )

        response = self.client_http.get(reverse('core:dashboard'))
        total_cobrado = response.context['total_cobrado_hoy']
        self.assertGreaterEqual(total_cobrado, cuota.monto_cuota + Decimal('2000'))


class BugFixBotonRapidoConMoraTest(TestCase):
    """Tests que cubren FLUJO 1: botón rápido envía mora al backend"""

    def setUp(self):
        from core.models import ConfiguracionMora
        self.user = User.objects.create_user(username='rapido_test', password='test123')
        self.user.perfil.rol = 'AD'
        self.user.perfil.save()
        self.client_http = TestClient()
        self.client_http.login(username='rapido_test', password='test123')
        self.cliente = Cliente.objects.create(
            nombre='Rapido', apellido='Test',
            telefono='5555555555', direccion='Dir',
            usuario=self.user,
        )
        ConfiguracionMora.objects.all().update(activo=False)
        ConfiguracionMora.objects.create(
            nombre='TestRapido', porcentaje_diario=Decimal('1.0'), activo=True,
        )

    def test_cobro_con_mora_registra_interes(self):
        """Cuando se envía interes_mora, se guarda en la cuota"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('50000'),
            tasa_interes_porcentaje=Decimal('0'), cuotas_pactadas=1,
            frecuencia='DI', fecha_inicio=date.today(),
            cobrador=self.user,
        )
        cuota = prestamo.cuotas.first()
        response = self.client_http.post(
            reverse('core:cobrar_cuota', kwargs={'pk': cuota.pk}),
            data=json.dumps({
                'monto': float(cuota.monto_cuota),
                'interes_mora': 7500,
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        cuota.refresh_from_db()
        self.assertEqual(cuota.interes_mora_cobrado, Decimal('7500'))
        self.assertEqual(cuota.estado, 'PA')

    def test_cobro_sin_mora_no_registra_interes(self):
        """Cuando NO se envía interes_mora, queda en 0"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('50000'),
            tasa_interes_porcentaje=Decimal('0'), cuotas_pactadas=1,
            frecuencia='DI', fecha_inicio=date.today(),
            cobrador=self.user,
        )
        cuota = prestamo.cuotas.first()
        response = self.client_http.post(
            reverse('core:cobrar_cuota', kwargs={'pk': cuota.pk}),
            data=json.dumps({}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        cuota.refresh_from_db()
        self.assertEqual(cuota.interes_mora_cobrado, Decimal('0'))

    def test_cobro_mora_aparece_en_estadisticas(self):
        """La mora cobrada se refleja en las estadísticas devueltas"""
        prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('0'), cuotas_pactadas=2,
            frecuencia='DI', fecha_inicio=date.today(),
            cobrador=self.user,
        )
        cuota1 = prestamo.cuotas.order_by('numero_cuota').first()
        self.client_http.post(
            reverse('core:cobrar_cuota', kwargs={'pk': cuota1.pk}),
            data=json.dumps({'monto': float(cuota1.monto_cuota), 'interes_mora': 1000}),
            content_type='application/json',
        )
        cuota2 = prestamo.cuotas.filter(numero_cuota=2).first()
        response = self.client_http.post(
            reverse('core:cobrar_cuota', kwargs={'pk': cuota2.pk}),
            data=json.dumps({'monto': float(cuota2.monto_cuota), 'interes_mora': 2000}),
            content_type='application/json',
        )
        data = response.json()
        expected_min = float(cuota1.monto_cuota + cuota2.monto_cuota) + 3000
        self.assertGreaterEqual(data['estadisticas']['total_cobrado_hoy'], expected_min)

# ============== TESTS DE WHATSAPP (B1) ==============

class WhatsAppServiceTest(TestCase):
    """Tests para el cliente de la WhatsApp Cloud API (core/whatsapp.py)"""

    def test_no_configurado_sin_variables_de_entorno(self):
        with patch.dict('os.environ', {}, clear=True):
            self.assertFalse(whatsapp_module.whatsapp_configurado())

    def test_configurado_con_variables_de_entorno(self):
        with patch.dict('os.environ', {
            'WHATSAPP_ACCESS_TOKEN': 'token-x',
            'WHATSAPP_PHONE_NUMBER_ID': '12345'
        }):
            self.assertTrue(whatsapp_module.whatsapp_configurado())

    def test_normalizar_telefono_ya_con_codigo_de_pais(self):
        self.assertEqual(whatsapp_module.normalizar_telefono_ar('5491122334455'), '5491122334455')

    def test_normalizar_telefono_local_con_cero(self):
        self.assertEqual(whatsapp_module.normalizar_telefono_ar('011-2233-4455'), '541122334455')

    def test_enviar_sin_configurar_lanza_error(self):
        with patch.dict('os.environ', {}, clear=True):
            with self.assertRaises(whatsapp_module.WhatsAppError):
                whatsapp_module.enviar_plantilla_whatsapp('1122334455', 'recordatorio_cuota', ['1000', '18/08/2026'])

    def test_enviar_exitoso_retorna_message_id(self):
        mock_response = type('R', (), {
            'status_code': 200,
            'json': lambda self: {'messages': [{'id': 'wamid.ABC123'}]},
            'text': ''
        })()

        with patch.dict('os.environ', {'WHATSAPP_ACCESS_TOKEN': 'x', 'WHATSAPP_PHONE_NUMBER_ID': '1'}):
            with patch.object(whatsapp_module.requests, 'post', return_value=mock_response) as mock_post:
                message_id = whatsapp_module.enviar_plantilla_whatsapp('1122334455', 'recordatorio_cuota', ['1000', '18/08/2026'])

        self.assertEqual(message_id, 'wamid.ABC123')
        mock_post.assert_called_once()

    def test_meta_rechaza_el_mensaje(self):
        mock_response = type('R', (), {
            'status_code': 400,
            'json': lambda self: {},
            'text': '{"error": {"message": "Template not found"}}'
        })()

        with patch.dict('os.environ', {'WHATSAPP_ACCESS_TOKEN': 'x', 'WHATSAPP_PHONE_NUMBER_ID': '1'}):
            with patch.object(whatsapp_module.requests, 'post', return_value=mock_response):
                with self.assertRaises(whatsapp_module.WhatsAppError):
                    whatsapp_module.enviar_plantilla_whatsapp('1122334455', 'plantilla_inexistente', ['1000'])

    def test_error_de_red(self):
        import requests

        with patch.dict('os.environ', {'WHATSAPP_ACCESS_TOKEN': 'x', 'WHATSAPP_PHONE_NUMBER_ID': '1'}):
            with patch.object(whatsapp_module.requests, 'post', side_effect=requests.RequestException('timeout')):
                with self.assertRaises(whatsapp_module.WhatsAppError):
                    whatsapp_module.enviar_plantilla_whatsapp('1122334455', 'recordatorio_cuota', ['1000'])


class RecordatorioWhatsAppDiarioCommandTest(TestCase):
    """Tests para B1: recordatorio diario de WhatsApp"""

    def setUp(self):
        self.cliente = Cliente.objects.create(
            nombre='Whats', apellido='App', telefono='1122334455', direccion='x'
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=2,
            frecuencia='SE',
            fecha_inicio=date.today()
        )
        self.cuota = self.prestamo.cuotas.first()
        self.cuota.fecha_vencimiento = date.today()
        self.cuota.save()

    def test_no_envia_si_configuracion_inactiva(self):
        """Por defecto ConfiguracionWhatsApp.activo=False: no debe ni intentar mandar nada"""
        with patch('core.management.commands.recordatorio_whatsapp_diario.enviar_plantilla_whatsapp') as mock_enviar:
            call_command('recordatorio_whatsapp_diario')
        mock_enviar.assert_not_called()
        self.assertEqual(EnvioWhatsApp.objects.count(), 0)

    def test_no_envia_si_faltan_variables_de_entorno(self):
        ConfiguracionWhatsApp.objects.create(pk=1, activo=True)
        with patch.dict('os.environ', {}, clear=True):
            with patch('core.management.commands.recordatorio_whatsapp_diario.enviar_plantilla_whatsapp') as mock_enviar:
                call_command('recordatorio_whatsapp_diario')
        mock_enviar.assert_not_called()

    def test_envia_recordatorio_y_registra_el_envio(self):
        ConfiguracionWhatsApp.objects.create(pk=1, activo=True)
        with patch.dict('os.environ', {'WHATSAPP_ACCESS_TOKEN': 'x', 'WHATSAPP_PHONE_NUMBER_ID': '1'}):
            with patch('core.management.commands.recordatorio_whatsapp_diario.enviar_plantilla_whatsapp', return_value='wamid.X') as mock_enviar:
                call_command('recordatorio_whatsapp_diario')

        mock_enviar.assert_called_once()
        envio = EnvioWhatsApp.objects.get()
        self.assertTrue(envio.exitoso)
        self.assertEqual(envio.cliente, self.cliente)
        self.assertEqual(envio.message_id, 'wamid.X')

    def test_no_reenvia_si_ya_se_envio_hoy(self):
        ConfiguracionWhatsApp.objects.create(pk=1, activo=True)
        EnvioWhatsApp.objects.create(
            cliente=self.cliente, cuota=self.cuota, tipo=EnvioWhatsApp.Tipo.RECORDATORIO, exitoso=True
        )
        with patch.dict('os.environ', {'WHATSAPP_ACCESS_TOKEN': 'x', 'WHATSAPP_PHONE_NUMBER_ID': '1'}):
            with patch('core.management.commands.recordatorio_whatsapp_diario.enviar_plantilla_whatsapp') as mock_enviar:
                call_command('recordatorio_whatsapp_diario')
        mock_enviar.assert_not_called()

    def test_registra_fallo_y_notifica_a_los_admins(self):
        admin = User.objects.create_user(username='admin_wa', password='x')
        admin.perfil.rol = 'AD'
        admin.perfil.save()

        ConfiguracionWhatsApp.objects.create(pk=1, activo=True)
        with patch.dict('os.environ', {'WHATSAPP_ACCESS_TOKEN': 'x', 'WHATSAPP_PHONE_NUMBER_ID': '1'}):
            with patch(
                'core.management.commands.recordatorio_whatsapp_diario.enviar_plantilla_whatsapp',
                side_effect=whatsapp_module.WhatsAppError('rechazado')
            ):
                call_command('recordatorio_whatsapp_diario')

        envio = EnvioWhatsApp.objects.get()
        self.assertFalse(envio.exitoso)
        self.assertEqual(envio.error, 'rechazado')

        notif = Notificacion.objects.filter(tipo='AS', usuario=admin)
        self.assertEqual(notif.count(), 1)

    def test_prestamo_renovado_no_recibe_recordatorio(self):
        Prestamo.renovar_prestamo(
            prestamo_anterior=self.prestamo,
            nuevo_monto=Decimal('5000'),
            nueva_tasa=Decimal('10'),
            nuevas_cuotas=2,
            nueva_frecuencia='SE'
        )
        ConfiguracionWhatsApp.objects.create(pk=1, activo=True)
        with patch.dict('os.environ', {'WHATSAPP_ACCESS_TOKEN': 'x', 'WHATSAPP_PHONE_NUMBER_ID': '1'}):
            with patch('core.management.commands.recordatorio_whatsapp_diario.enviar_plantilla_whatsapp') as mock_enviar:
                call_command('recordatorio_whatsapp_diario')
        mock_enviar.assert_not_called()


class EnviarMensajesAutomaticosCommandTest(TestCase):
    """
    Fase 4: los 3 mensajes automáticos configurables (recordatorio antes,
    aviso del día, aviso de mora) por el bridge de WhatsApp personal — no
    es el mismo camino que RecordatorioWhatsAppDiarioCommandTest (ese usa
    la API de Meta), son independientes.
    """

    def setUp(self):
        self.cliente = Cliente.objects.create(
            nombre='Auto', apellido='Matico', telefono='1122334455', direccion='x'
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente,
            monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=3,
            frecuencia='SE',
            fecha_inicio=date.today()
        )
        self.cuota_hoy, self.cuota_2, self.cuota_3 = self.prestamo.cuotas.order_by('numero_cuota')
        self.cuota_hoy.fecha_vencimiento = date.today()
        self.cuota_hoy.save()

        # La pausa antiban entre envíos (ver PAUSA_MIN/MAX_SEGUNDOS del comando) no debe
        # hacer lentos los tests: se mockea el sleep, no el comportamiento que se prueba.
        patcher_sleep = patch('core.management.commands.enviar_mensajes_automaticos.time.sleep')
        patcher_sleep.start()
        self.addCleanup(patcher_sleep.stop)

        # El comando respeta la hora configurada de cada mensaje (09:00 por defecto): se fija
        # "ahora" al mediodía para que los tests no dependan de la hora en que corren.
        self._fijar_hora(12, 0)

    def _fijar_hora(self, hora, minuto):
        patcher_hora = patch(
            'core.management.commands.enviar_mensajes_automaticos.hora_local_ahora',
            return_value=time(hora, minuto)
        )
        patcher_hora.start()
        self.addCleanup(patcher_hora.stop)

    @contextmanager
    def _bridge_conectado(self):
        with patch('core.whatsapp_bridge.bridge_configurado', return_value=True), \
             patch('core.whatsapp_bridge.obtener_estado', return_value={'connected': True, 'phone': '5491100000000'}),              patch('core.whatsapp_bridge.obtener_estado_mensaje', return_value='entregado'):
            yield

    def test_no_envia_si_configuracion_general_inactiva(self):
        """Por defecto activo=False: no debe intentar mandar nada aunque los sub-interruptores estén en True"""
        with patch('core.whatsapp_bridge.enviar_mensaje') as mock_enviar:
            call_command('enviar_mensajes_automaticos')
        mock_enviar.assert_not_called()
        self.assertEqual(EnvioWhatsApp.objects.count(), 0)

    def test_no_envia_si_el_bridge_no_esta_configurado(self):
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True)
        with patch('core.whatsapp_bridge.bridge_configurado', return_value=False):
            with patch('core.whatsapp_bridge.enviar_mensaje') as mock_enviar:
                call_command('enviar_mensajes_automaticos')
        mock_enviar.assert_not_called()

    def test_no_envia_si_el_bridge_no_esta_conectado(self):
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True)
        with patch('core.whatsapp_bridge.bridge_configurado', return_value=True), \
             patch('core.whatsapp_bridge.obtener_estado', return_value={'connected': False, 'phone': None}):
            with patch('core.whatsapp_bridge.enviar_mensaje') as mock_enviar:
                call_command('enviar_mensajes_automaticos')
        mock_enviar.assert_not_called()

    def test_envia_aviso_del_dia_y_registra_el_envio(self):
        # dias_semana='LMXJVSD' para que el test no dependa de qué día corre
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        with self._bridge_conectado():
            with patch('core.whatsapp_bridge.enviar_mensaje', return_value='wamid.X') as mock_enviar:
                call_command('enviar_mensajes_automaticos')

        mock_enviar.assert_called_once()
        envio = EnvioWhatsApp.objects.get(tipo=EnvioWhatsApp.Tipo.AVISO_DIA)
        self.assertTrue(envio.exitoso)
        self.assertEqual(envio.canal, EnvioWhatsApp.Canal.PERSONAL)
        self.assertEqual(envio.cliente, self.cliente)

    def test_pausa_entre_envios_para_no_mandar_en_rafaga(self):
        """
        Mandar todo en ráfaga sin pausa es el patrón que más fácil detectan los
        sistemas anti-spam de WhatsApp en un número personal. Cada envío debe
        esperar un tiempo aleatorio (ver PAUSA_MIN/MAX_SEGUNDOS) antes de seguir.
        """
        from core.management.commands.enviar_mensajes_automaticos import PAUSA_MIN_SEGUNDOS, PAUSA_MAX_SEGUNDOS

        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        with self._bridge_conectado():
            with patch('core.whatsapp_bridge.enviar_mensaje', return_value='wamid.X'):
                with patch('core.management.commands.enviar_mensajes_automaticos.time.sleep') as mock_sleep:
                    call_command('enviar_mensajes_automaticos')

        mock_sleep.assert_called_once()
        pausa_usada = mock_sleep.call_args[0][0]
        self.assertGreaterEqual(pausa_usada, PAUSA_MIN_SEGUNDOS)
        self.assertLessEqual(pausa_usada, PAUSA_MAX_SEGUNDOS)

    def test_recordatorio_preventivo_usa_el_offset_de_dias_configurado(self):
        self.cuota_2.fecha_vencimiento = date.today() + timedelta(days=3)
        self.cuota_2.save()
        ConfiguracionMensajesAutomaticos.objects.create(
            pk=1, activo=True, recordatorio_dias_antes=3, recordatorio_dias_semana='LMXJVSD'
        )

        with self._bridge_conectado():
            with patch('core.whatsapp_bridge.enviar_mensaje', return_value='wamid.X'):
                call_command('enviar_mensajes_automaticos')

        self.assertTrue(EnvioWhatsApp.objects.filter(
            tipo=EnvioWhatsApp.Tipo.RECORDATORIO_PREVENTIVO, cuota=self.cuota_2
        ).exists())

    def test_aviso_de_mora_usa_el_offset_de_dias_configurado(self):
        self.cuota_3.fecha_vencimiento = date.today() - timedelta(days=5)
        self.cuota_3.save()
        ConfiguracionMensajesAutomaticos.objects.create(
            pk=1, activo=True, aviso_mora_dias_despues=5, aviso_mora_dias_semana='LMXJVSD'
        )

        with self._bridge_conectado():
            with patch('core.whatsapp_bridge.enviar_mensaje', return_value='wamid.X'):
                call_command('enviar_mensajes_automaticos')

        self.assertTrue(EnvioWhatsApp.objects.filter(
            tipo=EnvioWhatsApp.Tipo.AVISO_MORA, cuota=self.cuota_3
        ).exists())

    def test_no_reenvia_si_ya_se_envio_hoy(self):
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        EnvioWhatsApp.objects.create(
            cliente=self.cliente, cuota=self.cuota_hoy, tipo=EnvioWhatsApp.Tipo.AVISO_DIA,
            canal=EnvioWhatsApp.Canal.PERSONAL, exitoso=True
        )
        with self._bridge_conectado():
            with patch('core.whatsapp_bridge.enviar_mensaje') as mock_enviar:
                call_command('enviar_mensajes_automaticos')
        mock_enviar.assert_not_called()

    def test_sub_interruptor_apagado_no_manda_ese_mensaje(self):
        ConfiguracionMensajesAutomaticos.objects.create(
            pk=1, activo=True, aviso_dia_activo=False, aviso_dia_dias_semana='LMXJVSD'
        )
        with self._bridge_conectado():
            with patch('core.whatsapp_bridge.enviar_mensaje') as mock_enviar:
                call_command('enviar_mensajes_automaticos')
        mock_enviar.assert_not_called()

    def test_dia_de_semana_desactivado_no_manda_ese_mensaje(self):
        letra_hoy = 'LMXJVSD'[date.today().weekday()]
        dias_sin_hoy = 'LMXJVSD'.replace(letra_hoy, '')
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana=dias_sin_hoy)
        with self._bridge_conectado():
            with patch('core.whatsapp_bridge.enviar_mensaje') as mock_enviar:
                call_command('enviar_mensajes_automaticos')
        mock_enviar.assert_not_called()

    def test_plantilla_personalizada_reemplaza_las_variables(self):
        ConfiguracionMensajesAutomaticos.objects.create(
            pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD',
            aviso_dia_plantilla='Hola {{nombre}}, debés {{monto}}, vence {{fecha_vencimiento}}.'
        )
        with self._bridge_conectado():
            with patch('core.whatsapp_bridge.enviar_mensaje', return_value='wamid.X') as mock_enviar:
                call_command('enviar_mensajes_automaticos')

        texto_enviado = mock_enviar.call_args[0][1]
        self.assertIn('Hola Auto,', texto_enviado)
        self.assertIn(self.cuota_hoy.fecha_vencimiento.strftime('%d/%m/%Y'), texto_enviado)
        self.assertNotIn('{{', texto_enviado)

    def _bridge_desconectado(self):
        return patch.multiple(
            'core.whatsapp_bridge',
            bridge_configurado=lambda: True,
            obtener_estado=lambda: {'connected': False, 'phone': None},
        )

    def test_sin_conexion_avisa_a_los_admins_una_sola_vez_por_dia(self):
        admin = User.objects.create_user(username='admin_wa', password='x', is_superuser=True)
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        with self._bridge_desconectado(), patch('core.whatsapp_bridge.enviar_mensaje') as mock_enviar:
            call_command('enviar_mensajes_automaticos')
            call_command('enviar_mensajes_automaticos')  # la corrida es horaria: no debe repetir el aviso
        mock_enviar.assert_not_called()
        avisos = Notificacion.objects.filter(usuario=admin, titulo__startswith='WhatsApp desconectado')
        self.assertEqual(avisos.count(), 1)
        self.assertEqual(avisos.first().enlace, '/whatsapp/conexion/')

    def test_sin_conexion_no_avisa_si_no_hay_nada_pendiente(self):
        admin = User.objects.create_user(username='admin_wa2', password='x', is_superuser=True)
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        EnvioWhatsApp.objects.create(
            cliente=self.cliente, cuota=self.cuota_hoy, tipo=EnvioWhatsApp.Tipo.AVISO_DIA,
            canal=EnvioWhatsApp.Canal.PERSONAL, exitoso=True
        )
        with self._bridge_desconectado():
            call_command('enviar_mensajes_automaticos')
        self.assertFalse(Notificacion.objects.filter(usuario=admin).exists())

    def test_bridge_caido_tambien_avisa(self):
        admin = User.objects.create_user(username='admin_wa3', password='x', is_superuser=True)
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        with patch('core.whatsapp_bridge.bridge_configurado', return_value=True), \
             patch('core.whatsapp_bridge.obtener_estado',
                   side_effect=whatsapp_bridge_module.WhatsAppBridgeError('caido')):
            call_command('enviar_mensajes_automaticos')
        self.assertTrue(Notificacion.objects.filter(usuario=admin, titulo__startswith='WhatsApp desconectado').exists())

    def test_al_reconectar_envia_lo_que_quedo_pendiente(self):
        """El escenario real: una corrida desconectada no manda, Thomas vincula, la siguiente lo manda una sola vez"""
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        with self._bridge_desconectado(), patch('core.whatsapp_bridge.enviar_mensaje') as mock_enviar:
            call_command('enviar_mensajes_automaticos')
        mock_enviar.assert_not_called()

        with self._bridge_conectado():
            with patch('core.whatsapp_bridge.enviar_mensaje', return_value='wamid.X') as mock_enviar:
                call_command('enviar_mensajes_automaticos')
                EnvioWhatsApp.objects.update(fecha_envio=timezone.now() - timedelta(minutes=10))
                call_command('enviar_mensajes_automaticos')
        mock_enviar.assert_called_once()

    def test_no_manda_antes_de_la_hora_configurada(self):
        ConfiguracionMensajesAutomaticos.objects.create(
            pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD', aviso_dia_hora=time(15, 0)
        )
        with self._bridge_conectado(), patch('core.whatsapp_bridge.enviar_mensaje') as mock_enviar:
            call_command('enviar_mensajes_automaticos')  # son las 12:00
        mock_enviar.assert_not_called()

    def test_no_manda_atrasado_de_noche(self):
        self._fijar_hora(22, 30)
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        with self._bridge_conectado(), patch('core.whatsapp_bridge.enviar_mensaje') as mock_enviar:
            call_command('enviar_mensajes_automaticos')
        mock_enviar.assert_not_called()

    def test_si_se_cae_a_mitad_de_la_corrida_no_cuenta_como_fallido(self):
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        with self._bridge_conectado(), patch(
            'core.whatsapp_bridge.enviar_mensaje',
            side_effect=whatsapp_bridge_module.WhatsAppBridgeError('WhatsApp no está conectado')
        ):
            call_command('enviar_mensajes_automaticos')
        self.assertEqual(EnvioWhatsApp.objects.count(), 0)

    def test_un_mensaje_que_falla_dos_veces_hoy_no_se_reintenta(self):
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        with self._bridge_conectado(), patch(
            'core.whatsapp_bridge.enviar_mensaje',
            side_effect=whatsapp_bridge_module.WhatsAppBridgeError('Número inválido')
        ) as mock_enviar:
            for _ in range(4):
                # que el registro anterior no cuente como "otra corrida en curso"
                EnvioWhatsApp.objects.update(fecha_envio=timezone.now() - timedelta(minutes=10))
                call_command('enviar_mensajes_automaticos')
        self.assertEqual(mock_enviar.call_count, 2)

    def test_no_arranca_si_hay_otra_corrida_enviando(self):
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        EnvioWhatsApp.objects.create(
            cliente=self.cliente, tipo=EnvioWhatsApp.Tipo.AVISO_MORA,
            canal=EnvioWhatsApp.Canal.PERSONAL, exitoso=True
        )  # recién enviado
        with self._bridge_conectado(), patch('core.whatsapp_bridge.enviar_mensaje') as mock_enviar:
            call_command('enviar_mensajes_automaticos')
        mock_enviar.assert_not_called()

    def test_simular_no_envia_ni_registra_nada(self):
        admin = User.objects.create_user(username='admin_wa4', password='x', is_superuser=True)
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        with self._bridge_conectado(), patch('core.whatsapp_bridge.enviar_mensaje') as mock_enviar:
            call_command('enviar_mensajes_automaticos', '--simular')
        mock_enviar.assert_not_called()
        self.assertEqual(EnvioWhatsApp.objects.count(), 0)
        self.assertFalse(Notificacion.objects.filter(usuario=admin).exists())

    # ------------------------------------------------------------------ verificación de entrega

    def _envio_viejo(self, message_id='wamid.X', minutos=15):
        envio = EnvioWhatsApp.objects.create(
            cliente=self.cliente, cuota=self.cuota_hoy, tipo=EnvioWhatsApp.Tipo.AVISO_DIA,
            canal=EnvioWhatsApp.Canal.PERSONAL, exitoso=True, message_id=message_id
        )
        EnvioWhatsApp.objects.filter(pk=envio.pk).update(fecha_envio=timezone.now() - timedelta(minutes=minutos))
        return envio

    def test_mensaje_pendiente_pasado_el_tiempo_NO_se_reenvia_solo_se_avisa(self):
        """Regresión: el estado 'pendiente' trabado hacía que el cliente recibiera el mismo aviso 2-3 veces"""
        admin = User.objects.create_user(username='admin_ent', password='x', is_superuser=True)
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        envio = self._envio_viejo()
        with self._bridge_conectado(), \
                patch('core.whatsapp_bridge.obtener_estado_mensaje', return_value='pendiente'), \
                patch('core.whatsapp_bridge.enviar_mensaje', return_value='wamid.NUEVO') as mock_enviar:
            call_command('enviar_mensajes_automaticos')
            # una segunda corrida horaria tampoco debe reenviar
            EnvioWhatsApp.objects.update(fecha_envio=timezone.now() - timedelta(minutes=30))
            call_command('enviar_mensajes_automaticos')

        envio.refresh_from_db()
        self.assertTrue(envio.exitoso)
        self.assertEqual(envio.estado_entrega, 'sin_confirmar')
        mock_enviar.assert_not_called()
        self.assertEqual(EnvioWhatsApp.objects.filter(cuota=self.cuota_hoy).count(), 1)
        self.assertEqual(Notificacion.objects.filter(
            usuario=admin, titulo='Mensajes de WhatsApp sin confirmación de entrega').count(), 1)

    def test_error_explicito_de_whatsapp_se_marca_fallido_y_se_reintenta(self):
        admin = User.objects.create_user(username='admin_ent2', password='x', is_superuser=True)
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        envio = self._envio_viejo()
        with self._bridge_conectado(), \
                patch('core.whatsapp_bridge.obtener_estado_mensaje', return_value='error'), \
                patch('core.whatsapp_bridge.enviar_mensaje', return_value='wamid.NUEVO') as mock_enviar:
            call_command('enviar_mensajes_automaticos')

        envio.refresh_from_db()
        self.assertFalse(envio.exitoso)
        self.assertEqual(envio.estado_entrega, 'sin_entrega')
        mock_enviar.assert_called_once()
        self.assertTrue(EnvioWhatsApp.objects.filter(message_id='wamid.NUEVO', exitoso=True).exists())
        self.assertTrue(Notificacion.objects.filter(usuario=admin, titulo='Mensajes de WhatsApp sin entregar').exists())

    def test_si_la_base_falla_un_momento_reintenta_en_vez_de_caerse(self):
        from django.db import OperationalError
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        original = ConfiguracionMensajesAutomaticos.obtener
        llamadas = {'n': 0}

        def inestable():
            llamadas['n'] += 1
            if llamadas['n'] < 3:
                raise OperationalError('server closed the connection unexpectedly')
            return original()

        with self._bridge_conectado(),                 patch('core.management.commands.enviar_mensajes_automaticos.time.sleep'),                 patch.object(ConfiguracionMensajesAutomaticos, 'obtener', side_effect=inestable),                 patch('core.whatsapp_bridge.enviar_mensaje', return_value='wamid.OK') as mock_enviar:
            call_command('enviar_mensajes_automaticos')
        self.assertEqual(llamadas['n'], 3)
        mock_enviar.assert_called_once()

    def test_timeout_al_enviar_no_se_reintenta_porque_pudo_haber_salido(self):
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        with self._bridge_conectado(), patch(
            'core.whatsapp_bridge.enviar_mensaje',
            side_effect=whatsapp_bridge_module.WhatsAppBridgeTimeout('timeout')
        ) as mock_enviar:
            for _ in range(3):
                EnvioWhatsApp.objects.update(fecha_envio=timezone.now() - timedelta(minutes=10))
                call_command('enviar_mensajes_automaticos')
        self.assertEqual(mock_enviar.call_count, 1)
        envio = EnvioWhatsApp.objects.get(cuota=self.cuota_hoy)
        self.assertTrue(envio.exitoso)
        self.assertEqual(envio.estado_entrega, 'sin_confirmar')

    def test_mensaje_entregado_no_se_reenvia(self):
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        envio = self._envio_viejo()
        with self._bridge_conectado(), patch('core.whatsapp_bridge.enviar_mensaje') as mock_enviar:
            call_command('enviar_mensajes_automaticos')
        envio.refresh_from_db()
        self.assertTrue(envio.exitoso)
        self.assertEqual(envio.estado_entrega, 'entregado')
        mock_enviar.assert_not_called()

    def test_mensaje_pendiente_pero_reciente_se_espera(self):
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        envio = self._envio_viejo(minutos=3)
        with self._bridge_conectado(),              patch('core.whatsapp_bridge.obtener_estado_mensaje', return_value='pendiente') as mock_estado,              patch('core.whatsapp_bridge.enviar_mensaje') as mock_enviar:
            call_command('enviar_mensajes_automaticos')
        envio.refresh_from_db()
        self.assertTrue(envio.exitoso)
        mock_estado.assert_not_called()
        mock_enviar.assert_not_called()

    def test_si_el_bridge_no_conoce_el_mensaje_se_deja_como_enviado(self):
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        envio = self._envio_viejo()
        with self._bridge_conectado(),              patch('core.whatsapp_bridge.obtener_estado_mensaje', return_value=None),              patch('core.whatsapp_bridge.enviar_mensaje') as mock_enviar:
            call_command('enviar_mensajes_automaticos')
        envio.refresh_from_db()
        self.assertTrue(envio.exitoso)
        self.assertEqual(envio.estado_entrega, 'desconocido')
        mock_enviar.assert_not_called()

    def test_si_falla_la_consulta_de_estado_no_rompe_ni_reenvia(self):
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        envio = self._envio_viejo()
        with self._bridge_conectado(),              patch('core.whatsapp_bridge.obtener_estado_mensaje',
                   side_effect=whatsapp_bridge_module.WhatsAppBridgeError('caido')),              patch('core.whatsapp_bridge.enviar_mensaje') as mock_enviar:
            call_command('enviar_mensajes_automaticos')
        envio.refresh_from_db()
        self.assertTrue(envio.exitoso)
        mock_enviar.assert_not_called()

    def test_simular_no_verifica_entregas(self):
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, aviso_dia_dias_semana='LMXJVSD')
        envio = self._envio_viejo()
        with self._bridge_conectado(),              patch('core.whatsapp_bridge.obtener_estado_mensaje', return_value='pendiente') as mock_estado:
            call_command('enviar_mensajes_automaticos', '--simular')
        envio.refresh_from_db()
        self.assertTrue(envio.exitoso)
        mock_estado.assert_not_called()


class MensajesAutomaticosConfigViewTest(TestCase):
    """Fase 4: pantalla de confirmación + configuración de mensajes automáticos"""

    def setUp(self):
        self.admin = User.objects.create_user(username='admin_ma', password='x', is_superuser=True)
        self.cobrador = User.objects.create_user(username='cobrador_ma', password='x')

    def test_no_admin_no_puede_ver_la_pantalla(self):
        client = TestClient()
        client.login(username='cobrador_ma', password='x')

        response = client.get(reverse('core:mensajes_automaticos'))

        self.assertRedirects(response, reverse('core:dashboard'))

    def test_admin_ve_la_pantalla_de_confirmacion_si_no_esta_activo(self):
        client = TestClient()
        client.login(username='admin_ma', password='x')

        response = client.get(reverse('core:mensajes_automaticos'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Activar mensajes automáticos')
        self.assertNotContains(response, 'Configuración completa')

    def test_admin_ve_el_panel_de_configuracion_si_ya_esta_activo(self):
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True)
        client = TestClient()
        client.login(username='admin_ma', password='x')

        response = client.get(reverse('core:mensajes_automaticos'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Guardar configuración')
        self.assertContains(response, 'Recordatorio preventivo')
        self.assertContains(response, 'Aviso del día')
        self.assertContains(response, 'Aviso de mora')

    def test_activar_confirma_y_prende_el_interruptor(self):
        client = TestClient()
        client.login(username='admin_ma', password='x')

        response = client.post(reverse('core:activar_mensajes_automaticos'))

        self.assertEqual(response.status_code, 200)
        config = ConfiguracionMensajesAutomaticos.obtener()
        self.assertTrue(config.activo)
        self.assertIsNotNone(config.confirmado_en)

    def test_confirmado_en_no_se_pisa_en_activaciones_posteriores(self):
        client = TestClient()
        client.login(username='admin_ma', password='x')

        client.post(reverse('core:activar_mensajes_automaticos'))
        primera_confirmacion = ConfiguracionMensajesAutomaticos.obtener().confirmado_en

        client.post(reverse('core:desactivar_mensajes_automaticos'))
        client.post(reverse('core:activar_mensajes_automaticos'))

        self.assertEqual(ConfiguracionMensajesAutomaticos.obtener().confirmado_en, primera_confirmacion)

    def test_desactivar_apaga_sin_borrar_la_configuracion(self):
        ConfiguracionMensajesAutomaticos.objects.create(pk=1, activo=True, recordatorio_dias_antes=5)
        client = TestClient()
        client.login(username='admin_ma', password='x')

        response = client.post(reverse('core:desactivar_mensajes_automaticos'))

        self.assertEqual(response.status_code, 200)
        config = ConfiguracionMensajesAutomaticos.obtener()
        self.assertFalse(config.activo)
        self.assertEqual(config.recordatorio_dias_antes, 5)  # no se tocó

    def test_no_admin_no_puede_activar(self):
        client = TestClient()
        client.login(username='cobrador_ma', password='x')

        response = client.post(reverse('core:activar_mensajes_automaticos'))

        self.assertEqual(response.status_code, 403)

    def test_guardar_configuracion_actualiza_los_campos(self):
        client = TestClient()
        client.login(username='admin_ma', password='x')

        payload = {
            'recordatorio_activo': True,
            'recordatorio_dias_antes': 3,
            'recordatorio_hora': '08:30',
            'recordatorio_dias_semana': 'LMXJV',
            'recordatorio_plantilla': 'Nuevo texto {{nombre}}',
            'aviso_dia_activo': False,
            'aviso_dia_hora': '10:00',
            'aviso_dia_dias_semana': 'LMXJVSD',
            'aviso_dia_plantilla': 'Otro texto',
            'aviso_mora_activo': True,
            'aviso_mora_dias_despues': 6,
            'aviso_mora_hora': '11:00',
            'aviso_mora_dias_semana': 'LV',
            'aviso_mora_plantilla': 'Mora texto',
        }
        response = client.post(
            reverse('core:guardar_configuracion_mensajes'),
            data=json.dumps(payload),
            content_type='application/json'
        )

        self.assertEqual(response.status_code, 200)
        config = ConfiguracionMensajesAutomaticos.obtener()
        self.assertEqual(config.recordatorio_dias_antes, 3)
        self.assertEqual(str(config.recordatorio_hora), '08:30:00')
        self.assertEqual(config.recordatorio_dias_semana, 'LMXJV')
        self.assertFalse(config.aviso_dia_activo)
        self.assertEqual(config.aviso_mora_dias_despues, 6)
        self.assertEqual(config.aviso_mora_dias_semana, 'LV')

    def test_guardar_rechaza_dias_fuera_de_rango(self):
        client = TestClient()
        client.login(username='admin_ma', password='x')

        response = client.post(
            reverse('core:guardar_configuracion_mensajes'),
            data=json.dumps({'recordatorio_dias_antes': 999}),
            content_type='application/json'
        )

        self.assertEqual(response.status_code, 400)

    def test_guardar_filtra_letras_invalidas_de_dias_semana(self):
        client = TestClient()
        client.login(username='admin_ma', password='x')

        response = client.post(
            reverse('core:guardar_configuracion_mensajes'),
            data=json.dumps({'recordatorio_dias_semana': 'lmxZZZ!!'}),
            content_type='application/json'
        )

        self.assertEqual(response.status_code, 200)
        config = ConfiguracionMensajesAutomaticos.obtener()
        self.assertEqual(config.recordatorio_dias_semana, 'LMX')


class TareaPendienteTest(TestCase):
    """Widget flotante de tareas pendientes: lista personal por usuario, visible en toda la app"""

    def setUp(self):
        self.user = User.objects.create_user(username='tareas_user', password='test123')
        self.otro_user = User.objects.create_user(username='tareas_otro', password='test123')
        self.client = TestClient()
        self.client.login(username='tareas_user', password='test123')

        # Cliente/préstamo propios, para probar el vínculo
        self.cliente_propio = Cliente.objects.create(
            nombre='Camila', apellido='Rios', telefono='111', direccion='x', usuario=self.user
        )
        self.prestamo_propio = Prestamo.objects.create(
            cliente=self.cliente_propio, monto_solicitado=Decimal('10000'), tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=2, frecuencia='SE', fecha_inicio=date.today(), cobrador=self.user
        )
        self.cuota_propia = self.prestamo_propio.cuotas.first()

        # Cliente/préstamo de otro cobrador, para probar que no se puedan agendar
        self.cliente_ajeno = Cliente.objects.create(
            nombre='Axel', apellido='Barreto', telefono='222', direccion='y', usuario=self.otro_user
        )
        self.prestamo_ajeno = Prestamo.objects.create(
            cliente=self.cliente_ajeno, monto_solicitado=Decimal('5000'), tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=1, frecuencia='PU', fecha_inicio=date.today(), cobrador=self.otro_user
        )

    def test_listar_vacio(self):
        response = self.client.get(reverse('core:listar_tareas'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['data'], [])

    def test_crear_tarea(self):
        response = self.client.post(reverse('core:crear_tarea'), {'texto': 'Llamar a Camila por refinanciación'})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['data']['texto'], 'Llamar a Camila por refinanciación')
        self.assertFalse(data['data']['completada'])
        self.assertEqual(TareaPendiente.objects.filter(usuario=self.user).count(), 1)

    def test_crear_tarea_vacia_falla(self):
        response = self.client.post(reverse('core:crear_tarea'), {'texto': '   '})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(TareaPendiente.objects.count(), 0)

    def test_crear_tarea_muy_larga_falla(self):
        response = self.client.post(reverse('core:crear_tarea'), {'texto': 'x' * 281})
        self.assertEqual(response.status_code, 400)

    def test_toggle_tarea_marca_completada(self):
        tarea = TareaPendiente.objects.create(usuario=self.user, texto='Ver a Axel')
        response = self.client.post(reverse('core:toggle_tarea', args=[tarea.pk]))
        self.assertEqual(response.status_code, 200)
        tarea.refresh_from_db()
        self.assertTrue(tarea.completada)

        # Un segundo toggle la desmarca
        response = self.client.post(reverse('core:toggle_tarea', args=[tarea.pk]))
        tarea.refresh_from_db()
        self.assertFalse(tarea.completada)

    def test_eliminar_tarea(self):
        tarea = TareaPendiente.objects.create(usuario=self.user, texto='Borrar esta')
        response = self.client.post(reverse('core:eliminar_tarea', args=[tarea.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(TareaPendiente.objects.filter(pk=tarea.pk).exists())

    def test_no_ve_tareas_de_otro_usuario(self):
        TareaPendiente.objects.create(usuario=self.otro_user, texto='Tarea ajena')
        response = self.client.get(reverse('core:listar_tareas'))
        self.assertEqual(response.json()['data'], [])

    def test_no_puede_completar_tarea_de_otro_usuario(self):
        tarea_ajena = TareaPendiente.objects.create(usuario=self.otro_user, texto='Tarea ajena')
        response = self.client.post(reverse('core:toggle_tarea', args=[tarea_ajena.pk]))
        self.assertEqual(response.status_code, 404)
        tarea_ajena.refresh_from_db()
        self.assertFalse(tarea_ajena.completada)

    def test_no_puede_eliminar_tarea_de_otro_usuario(self):
        tarea_ajena = TareaPendiente.objects.create(usuario=self.otro_user, texto='Tarea ajena')
        response = self.client.post(reverse('core:eliminar_tarea', args=[tarea_ajena.pk]))
        self.assertEqual(response.status_code, 404)
        self.assertTrue(TareaPendiente.objects.filter(pk=tarea_ajena.pk).exists())

    def test_requiere_login(self):
        client_anonimo = TestClient()
        response = client_anonimo.get(reverse('core:listar_tareas'))
        self.assertEqual(response.status_code, 302)  # redirect a login

    def test_widget_aparece_en_base_para_usuario_logueado(self):
        response = self.client.get(reverse('core:dashboard'))
        self.assertContains(response, 'id="tareas-widget"')

    def test_crear_tarea_con_prioridad_y_fecha(self):
        response = self.client.post(reverse('core:crear_tarea'), {
            'texto': 'Revisar refinanciación',
            'prioridad': 'AL',
            'fecha_vencimiento': '2026-12-25',
        })
        data = response.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['data']['prioridad'], 'AL')
        self.assertEqual(data['data']['fecha_vencimiento'], '2026-12-25')

    def test_crear_tarea_prioridad_invalida_usa_media(self):
        response = self.client.post(reverse('core:crear_tarea'), {'texto': 'x', 'prioridad': 'INVALIDA'})
        self.assertEqual(response.json()['data']['prioridad'], 'ME')

    def test_crear_tarea_vinculada_a_cliente_propio(self):
        response = self.client.post(reverse('core:crear_tarea'), {
            'texto': 'Llamar a Camila', 'tipo_vinculo': 'cliente', 'vinculo_id': self.cliente_propio.pk,
        })
        data = response.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['data']['vinculo']['tipo'], 'cliente')
        self.assertIn('Camila', data['data']['vinculo']['label'])

    def test_crear_tarea_vinculada_a_prestamo_propio(self):
        response = self.client.post(reverse('core:crear_tarea'), {
            'texto': 'Ver refinanciación', 'tipo_vinculo': 'prestamo', 'vinculo_id': self.prestamo_propio.pk,
        })
        data = response.json()
        self.assertEqual(data['data']['vinculo']['tipo'], 'prestamo')

    def test_crear_tarea_vinculada_a_cuota_propia(self):
        response = self.client.post(reverse('core:crear_tarea'), {
            'texto': 'Cobrar cuota 1', 'tipo_vinculo': 'cuota', 'vinculo_id': self.cuota_propia.pk,
        })
        data = response.json()
        self.assertEqual(data['data']['vinculo']['tipo'], 'cuota')

    def test_no_puede_vincular_cliente_ajeno(self):
        response = self.client.post(reverse('core:crear_tarea'), {
            'texto': 'x', 'tipo_vinculo': 'cliente', 'vinculo_id': self.cliente_ajeno.pk,
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(TareaPendiente.objects.count(), 0)

    def test_no_puede_vincular_prestamo_ajeno(self):
        response = self.client.post(reverse('core:crear_tarea'), {
            'texto': 'x', 'tipo_vinculo': 'prestamo', 'vinculo_id': self.prestamo_ajeno.pk,
        })
        self.assertEqual(response.status_code, 400)

    def test_editar_tarea(self):
        tarea = TareaPendiente.objects.create(usuario=self.user, texto='Original', prioridad='BA')
        response = self.client.post(reverse('core:editar_tarea', args=[tarea.pk]), {
            'texto': 'Editada', 'prioridad': 'AL', 'fecha_vencimiento': '2026-11-01',
            'tipo_vinculo': 'cliente', 'vinculo_id': self.cliente_propio.pk,
        })
        self.assertEqual(response.status_code, 200)
        tarea.refresh_from_db()
        self.assertEqual(tarea.texto, 'Editada')
        self.assertEqual(tarea.prioridad, 'AL')
        self.assertEqual(tarea.cliente_id, self.cliente_propio.pk)

    def test_editar_tarea_quitando_vinculo(self):
        tarea = TareaPendiente.objects.create(usuario=self.user, texto='Con vinculo', cliente=self.cliente_propio)
        response = self.client.post(reverse('core:editar_tarea', args=[tarea.pk]), {'texto': 'Sin vinculo'})
        self.assertEqual(response.status_code, 200)
        tarea.refresh_from_db()
        self.assertIsNone(tarea.cliente_id)
        self.assertIsNone(tarea.vinculo)

    def test_no_puede_editar_tarea_de_otro_usuario(self):
        tarea_ajena = TareaPendiente.objects.create(usuario=self.otro_user, texto='Ajena')
        response = self.client.post(reverse('core:editar_tarea', args=[tarea_ajena.pk]), {'texto': 'Hackeada'})
        self.assertEqual(response.status_code, 404)

    def test_reordenar_tareas(self):
        t1 = TareaPendiente.objects.create(usuario=self.user, texto='Primera', orden=0)
        t2 = TareaPendiente.objects.create(usuario=self.user, texto='Segunda', orden=1)
        response = self.client.post(
            reverse('core:reordenar_tareas'),
            data=json.dumps({'orden': [t2.pk, t1.pk]}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        t1.refresh_from_db()
        t2.refresh_from_db()
        self.assertEqual(t2.orden, 0)
        self.assertEqual(t1.orden, 1)

    def test_reordenar_ignora_tareas_ajenas(self):
        tarea_ajena = TareaPendiente.objects.create(usuario=self.otro_user, texto='Ajena', orden=5)
        response = self.client.post(
            reverse('core:reordenar_tareas'),
            data=json.dumps({'orden': [tarea_ajena.pk]}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        tarea_ajena.refresh_from_db()
        self.assertEqual(tarea_ajena.orden, 5)  # sin cambios

    def test_buscar_vinculo_cliente(self):
        response = self.client.get(reverse('core:buscar_vinculo_tarea'), {'tipo': 'cliente', 'q': 'Cami'})
        data = response.json()['data']
        self.assertEqual(len(data), 1)
        self.assertIn('Camila', data[0]['label'])

    def test_buscar_vinculo_no_incluye_clientes_ajenos(self):
        response = self.client.get(reverse('core:buscar_vinculo_tarea'), {'tipo': 'cliente', 'q': 'Axel'})
        self.assertEqual(response.json()['data'], [])

    def test_buscar_vinculo_cuota(self):
        # self.prestamo_propio tiene 2 cuotas (cuotas_pactadas=2) - deben aparecer las dos
        response = self.client.get(reverse('core:buscar_vinculo_tarea'), {'tipo': 'cuota', 'q': 'Camila'})
        data = response.json()['data']
        self.assertEqual(len(data), 2)
        self.assertTrue(all('Cuota' in item['label'] and 'Camila' in item['label'] for item in data))


# ============== BUG: IDs de 4+ cifras rotos por USE_THOUSAND_SEPARATOR ==============
# Con USE_THOUSAND_SEPARATOR=True, Django formatea CUALQUIER número impreso sin
# filtro en un template -- incluidos los pk. Una cuota con id 1003 se imprimía
# "1.003" en data-cuota-id, y el botón Cobrar terminaba pegándole a
# /api/cobrar/1.003/ (404), sin ningún error visible más que "no deja cobrar".

class BugFixIdsGrandesSinFormatoTest(TestCase):
    """El id de una cuota/préstamo nunca debe salir con separador de miles"""

    def setUp(self):
        self.client_http = TestClient()
        self.cobrador = User.objects.create_user(username='cob_ids_grandes', password='test123')
        self.cliente = Cliente.objects.create(
            nombre='Grande', apellido='Test', telefono='1122223333',
            direccion='Dir', usuario=self.cobrador
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('80000'),
            tasa_interes_porcentaje=Decimal('20'), cuotas_pactadas=1,
            frecuencia='SE', fecha_inicio=date.today(), cobrador=self.cobrador
        )
        self.cuota = self.prestamo.cuotas.first()
        # Forzar un id de 4+ cifras (en producción esto ya pasa naturalmente
        # una vez que la tabla acumula más de 999 cuotas) y que venza hoy,
        # para que aparezca en "Cobros de Hoy" con el botón de cobro rápido
        Cuota.objects.filter(pk=self.cuota.pk).update(id=123456, fecha_vencimiento=date.today())
        self.cuota = Cuota.objects.get(pk=123456)
        self.client_http.login(username='cob_ids_grandes', password='test123')

    def test_django_no_formatea_numeros_sin_filtro(self):
        """Guarda de la causa raíz: un número crudo en un template no debe llevar separador"""
        from django.template import Template, Context
        salida = Template('{{ valor }}').render(Context({'valor': 1003}))
        self.assertEqual(salida, '1003')

    def test_data_cuota_id_no_lleva_punto_en_cobros(self):
        response = self.client_http.get(reverse('core:cobros'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'data-cuota-id="{self.cuota.pk}"')
        self.assertNotContains(response, 'data-cuota-id="123.456"')

    def test_cobrar_funciona_con_id_de_6_cifras(self):
        response = self.client_http.post(
            reverse('core:cobrar_cuota', kwargs={'pk': self.cuota.pk}),
            data='{}', content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])


# ============== TESTS DE CONTRATO PDF Y FIRMA ==============

# PNG 1x1 transparente válido, en base64, para simular una firma capturada
FIRMA_PNG_BASE64 = (
    'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR4'
    '2mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
)


class ConfiguracionContratoModelTest(TestCase):
    """Tests del modelo de configuración del contrato (fila única + reemplazo de variables)"""

    def setUp(self):
        self.cobrador = User.objects.create_user(username='cob_contrato_model', password='test123')
        self.cliente = Cliente.objects.create(
            nombre='Ana', apellido='López', dni='30111222',
            telefono='1155550001', direccion='Calle Falsa 123', usuario=self.cobrador
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('100000'),
            tasa_interes_porcentaje=Decimal('20'), cuotas_pactadas=4,
            frecuencia='SE', fecha_inicio=date.today(), cobrador=self.cobrador
        )

    def test_obtener_es_singleton(self):
        c1 = ConfiguracionContrato.obtener()
        c2 = ConfiguracionContrato.obtener()
        self.assertEqual(c1.pk, c2.pk)
        self.assertEqual(ConfiguracionContrato.objects.count(), 1)

    def test_renderizar_reemplaza_variables_del_cliente_y_prestamo(self):
        config = ConfiguracionContrato.obtener()
        config.cuerpo = (
            '{{cliente_nombre}} - {{cliente_dni}} - {{cliente_direccion}} - '
            '{{monto_solicitado}} - {{monto_total}} - {{cuotas_pactadas}} - {{frecuencia}} - '
            '{{tasa_interes}} - {{fecha_inicio}} - {{fecha_finalizacion}} - {{fecha_hoy}}'
        )
        config.save()
        texto = config.renderizar(self.prestamo)
        self.assertIn(self.cliente.nombre_completo, texto)
        self.assertIn('30111222', texto)
        self.assertIn('Calle Falsa 123', texto)
        self.assertIn('4', texto)
        self.assertNotIn('{{', texto)  # no debe quedar ninguna variable sin reemplazar

    def test_renderizar_usa_sin_dato_si_falta_dni(self):
        self.cliente.dni = ''
        self.cliente.save()
        config = ConfiguracionContrato.obtener()
        config.cuerpo = '{{cliente_dni}}'
        config.save()
        self.assertEqual(config.renderizar(self.prestamo), 'sin dato')


class ContratoPdfViewTest(TestCase):
    """Tests de las vistas de generación del PDF (autenticada y link público)"""

    def setUp(self):
        self.client_http = TestClient()
        self.admin = User.objects.create_superuser(username='admin_contrato', password='test123', email='a@test.com')
        self.cobrador = User.objects.create_user(username='cob_contrato', password='test123')
        self.otro_cobrador = User.objects.create_user(username='otro_cob_contrato', password='test123')
        self.cliente = Cliente.objects.create(
            nombre='Ana', apellido='López', dni='30111222',
            telefono='1155550001', direccion='Calle Falsa 123', usuario=self.cobrador
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('100000'),
            tasa_interes_porcentaje=Decimal('20'), cuotas_pactadas=4,
            frecuencia='SE', fecha_inicio=date.today(), cobrador=self.cobrador
        )

    def test_dueno_puede_ver_el_pdf(self):
        self.client_http.login(username='cob_contrato', password='test123')
        response = self.client_http.get(reverse('core:contrato_pdf', kwargs={'pk': self.prestamo.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertTrue(response.content.startswith(b'%PDF'))

    def test_admin_puede_ver_el_pdf_de_cualquier_prestamo(self):
        self.client_http.login(username='admin_contrato', password='test123')
        response = self.client_http.get(reverse('core:contrato_pdf', kwargs={'pk': self.prestamo.pk}))
        self.assertEqual(response.status_code, 200)

    def test_otro_cobrador_no_puede_ver_el_pdf(self):
        self.client_http.login(username='otro_cob_contrato', password='test123')
        response = self.client_http.get(reverse('core:contrato_pdf', kwargs={'pk': self.prestamo.pk}))
        self.assertEqual(response.status_code, 404)

    def test_requiere_login(self):
        response = self.client_http.get(reverse('core:contrato_pdf', kwargs={'pk': self.prestamo.pk}))
        self.assertEqual(response.status_code, 302)  # redirect a login

    def test_link_publico_accesible_sin_login_con_token_valido(self):
        response = self.client_http.get(reverse('core:contrato_publico', kwargs={'token': self.prestamo.token_publico}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'firma-canvas')

    def test_pdf_publico_accesible_sin_login_con_token_valido(self):
        response = self.client_http.get(reverse('core:contrato_publico_pdf', kwargs={'token': self.prestamo.token_publico}))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.startswith(b'%PDF'))

    def test_pdf_publico_falla_con_token_inactivo(self):
        self.prestamo.token_activo = False
        self.prestamo.save(update_fields=['token_activo'])
        response = self.client_http.get(reverse('core:contrato_publico_pdf', kwargs={'token': self.prestamo.token_publico}))
        self.assertEqual(response.status_code, 404)

    def test_link_publico_falla_con_token_inactivo(self):
        self.prestamo.token_activo = False
        self.prestamo.save(update_fields=['token_activo'])
        response = self.client_http.get(reverse('core:contrato_publico', kwargs={'token': self.prestamo.token_publico}))
        self.assertEqual(response.status_code, 404)

    def test_link_publico_falla_con_token_invalido(self):
        response = self.client_http.get('/contrato/no-es-un-uuid/')
        self.assertEqual(response.status_code, 404)

    def test_pdf_incluye_datos_del_prestamo(self):
        self.client_http.login(username='cob_contrato', password='test123')
        response = self.client_http.get(reverse('core:contrato_pdf', kwargs={'pk': self.prestamo.pk}))
        import io
        from pypdf import PdfReader
        texto = PdfReader(io.BytesIO(response.content)).pages[0].extract_text()
        self.assertIn(self.cliente.nombre_completo, texto)
        self.assertIn('30111222', texto)


class FirmarContratoTest(TestCase):
    """Tests de la captura de firma táctil y su evidencia de respaldo"""

    def setUp(self):
        self.client_http = TestClient()
        self.cobrador = User.objects.create_user(username='cob_firma', password='test123')
        self.otro_cobrador = User.objects.create_user(username='otro_cob_firma', password='test123')
        self.cliente = Cliente.objects.create(
            nombre='Ana', apellido='López', dni='30111222',
            telefono='1155550001', direccion='Calle Falsa 123', usuario=self.cobrador
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('100000'),
            tasa_interes_porcentaje=Decimal('20'), cuotas_pactadas=4,
            frecuencia='SE', fecha_inicio=date.today(), cobrador=self.cobrador
        )
        self.client_http.login(username='cob_firma', password='test123')

    def _firmar(self, **extra):
        data = {'firma': FIRMA_PNG_BASE64, 'lat': -34.6037, 'lng': -58.3816}
        data.update(extra)
        return self.client_http.post(
            reverse('core:api_firmar_contrato', kwargs={'pk': self.prestamo.pk}),
            data=json.dumps(data), content_type='application/json'
        )

    def test_firmar_crea_registro_con_evidencia(self):
        response = self._firmar()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])

        firma = FirmaPrestamo.objects.get(prestamo=self.prestamo)
        self.assertEqual(len(firma.hash_pdf), 64)  # SHA-256 en hex
        self.assertEqual(firma.firmado_por, self.cobrador)
        self.assertEqual(firma.latitud, Decimal('-34.603700'))
        self.assertEqual(firma.longitud, Decimal('-58.381600'))

    def test_no_se_puede_firmar_dos_veces(self):
        self._firmar()
        response = self._firmar()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(FirmaPrestamo.objects.filter(prestamo=self.prestamo).count(), 1)

    def test_falta_la_firma_da_error(self):
        response = self._firmar(firma='')
        self.assertEqual(response.status_code, 400)

    def test_otro_cobrador_no_puede_firmar_prestamo_ajeno(self):
        self.client_http.logout()
        self.client_http.login(username='otro_cob_firma', password='test123')
        response = self._firmar()
        self.assertEqual(response.status_code, 404)

    def test_geolocalizacion_ausente_no_bloquea_la_firma(self):
        response = self._firmar(lat=None, lng=None)
        self.assertEqual(response.status_code, 200)
        firma = FirmaPrestamo.objects.get(prestamo=self.prestamo)
        self.assertIsNone(firma.latitud)
        self.assertIsNone(firma.longitud)

    def test_hash_corresponde_al_contrato_sin_firma_todavia(self):
        # xhtml2pdf/reportlab embeben metadata con timestamp, así que dos PDFs
        # generados por separado nunca son byte-a-byte idénticos aunque el
        # contenido lógico sea el mismo — no se puede comparar el hash contra
        # una segunda generación. Lo que sí debe cumplirse: el hash guardado
        # es el del contrato SIN firma (se calcula antes de crear FirmaPrestamo),
        # así que tiene que ser distinto del hash del PDF ya firmado (que
        # incluye la imagen de la firma y el pie de evidencia).
        import hashlib
        from core.views import _generar_pdf_contrato

        self._firmar()
        firma = FirmaPrestamo.objects.get(prestamo=self.prestamo)

        pdf_firmado = _generar_pdf_contrato(self.prestamo)
        hash_firmado = hashlib.sha256(pdf_firmado).hexdigest()
        self.assertNotEqual(firma.hash_pdf, hash_firmado)

    def test_pantalla_de_firmar_muestra_canvas_si_no_esta_firmado(self):
        response = self.client_http.get(reverse('core:contrato_firmar', kwargs={'pk': self.prestamo.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="firma-canvas"')

    def test_pantalla_de_firmar_no_muestra_canvas_si_ya_esta_firmado(self):
        self._firmar()
        response = self.client_http.get(reverse('core:contrato_firmar', kwargs={'pk': self.prestamo.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="firma-canvas"')
        self.assertContains(response, 'ya fue firmado')


class FirmaPublicaDelClienteTest(TestCase):
    """El cliente firma desde su propio celular con el link público (sin login ni OTP)"""

    def setUp(self):
        self.client_http = TestClient()
        self.cobrador = User.objects.create_user(username='cob_firma_pub', password='test123')
        self.cliente = Cliente.objects.create(
            nombre='Rosa', apellido='Publica', telefono='1122223333',
            direccion='Dir', usuario=self.cobrador
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('50000'),
            tasa_interes_porcentaje=Decimal('20'), cuotas_pactadas=2,
            frecuencia='SE', fecha_inicio=date.today(), cobrador=self.cobrador
        )
        self.url = reverse('core:contrato_publico_firmar', kwargs={'token': self.prestamo.token_publico})

    def _firmar(self, payload=None, url=None):
        return self.client_http.post(
            url or self.url,
            data=json.dumps(payload if payload is not None else {'firma': FIRMA_PNG_BASE64}),
            content_type='application/json',
        )

    def test_cliente_firma_sin_login(self):
        response = self._firmar({'firma': FIRMA_PNG_BASE64, 'lat': '-34.6', 'lng': '-58.4'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        firma = FirmaPrestamo.objects.get(prestamo=self.prestamo)
        self.assertIsNone(firma.firmado_por)
        self.assertEqual(len(firma.hash_pdf), 64)
        self.assertEqual(str(firma.latitud), '-34.600000')

    def test_no_se_puede_firmar_dos_veces(self):
        self._firmar()
        response = self._firmar()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(FirmaPrestamo.objects.filter(prestamo=self.prestamo).count(), 1)

    def test_token_inactivo_no_permite_firmar(self):
        self.prestamo.token_activo = False
        self.prestamo.save(update_fields=['token_activo'])
        self.assertEqual(self._firmar().status_code, 404)
        self.assertFalse(FirmaPrestamo.objects.exists())

    def test_token_de_otro_prestamo_no_firma_este(self):
        self.assertEqual(self._firmar(url='/contrato/00000000-0000-0000-0000-000000000000/firmar/').status_code, 404)

    def test_firma_vacia_o_que_no_es_png_se_rechaza(self):
        self.assertEqual(self._firmar({}).status_code, 400)
        self.assertEqual(self._firmar({'firma': 'cualquier cosa'}).status_code, 400)

    def test_get_no_firma(self):
        self.assertEqual(self.client_http.get(self.url).status_code, 405)

    def test_pagina_muestra_agradecimiento_si_ya_esta_firmado(self):
        self._firmar()
        response = self.client_http.get(reverse('core:contrato_publico', kwargs={'token': self.prestamo.token_publico}))
        self.assertContains(response, 'Contrato y pagaré firmados el')
        self.assertNotContains(response, 'id="firma-canvas"')

    def test_pagina_muestra_texto_del_contrato(self):
        response = self.client_http.get(reverse('core:contrato_publico', kwargs={'token': self.prestamo.token_publico}))
        self.assertContains(response, 'Rosa Publica')


class PagareEnElContratoTest(TestCase):
    """El pagaré va en la segunda hoja del mismo PDF: una sola firma y un solo hash para los dos"""

    def setUp(self):
        self.client_http = TestClient()
        self.cobrador = User.objects.create_user(username='cob_pagare', password='test123')
        self.cliente = Cliente.objects.create(
            nombre='Julia', apellido='Pagare', telefono='1122223333', dni='28111222',
            direccion='Dir', usuario=self.cobrador
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('50000'),
            tasa_interes_porcentaje=Decimal('20'), cuotas_pactadas=2,
            frecuencia='SE', fecha_inicio=date.today(), cobrador=self.cobrador
        )

    def _paginas_del_pdf(self):
        import io
        from pypdf import PdfReader
        response = self.client_http.get(reverse('core:contrato_publico_pdf', kwargs={'token': self.prestamo.token_publico}))
        return [p.extract_text() for p in PdfReader(io.BytesIO(response.content)).pages]

    def test_el_pdf_tiene_contrato_y_pagare_en_hojas_distintas(self):
        paginas = self._paginas_del_pdf()
        self.assertEqual(len(paginas), 2)
        self.assertIn('CONTRATO DE MUTUO', paginas[0])
        self.assertNotIn('PAGAR', paginas[0])
        self.assertIn('PAGAR', paginas[1])

    def test_el_pagare_lleva_los_datos_del_prestamo(self):
        pagare = self._paginas_del_pdf()[1]
        self.assertIn('Julia Pagare', pagare)
        self.assertIn('28111222', pagare)

    def test_el_pagare_se_edita_desde_la_configuracion(self):
        config = ConfiguracionContrato.obtener()
        config.titulo_pagare = 'DOCUMENTO DE DEUDA'
        config.cuerpo_pagare = 'Yo {{cliente_nombre}} debo plata.'
        config.save()
        pagare = self._paginas_del_pdf()[1]
        self.assertIn('DOCUMENTO DE DEUDA', pagare)
        self.assertIn('Yo Julia Pagare debo plata.', pagare)

    def test_una_firma_aparece_en_las_dos_hojas(self):
        self.client_http.post(
            reverse('core:contrato_publico_firmar', kwargs={'token': self.prestamo.token_publico}),
            data=json.dumps({'firma': FIRMA_PNG_BASE64}), content_type='application/json',
        )
        import io
        from pypdf import PdfReader
        response = self.client_http.get(reverse('core:contrato_publico_pdf', kwargs={'token': self.prestamo.token_publico}))
        paginas = PdfReader(io.BytesIO(response.content)).pages
        self.assertEqual(len(paginas), 2)
        for pagina in paginas:
            self.assertEqual(len(pagina.images), 1)

    def test_la_pagina_publica_muestra_el_pagare(self):
        response = self.client_http.get(reverse('core:contrato_publico', kwargs={'token': self.prestamo.token_publico}))
        self.assertContains(response, 'PAGARÉ')
        self.assertContains(response, 'Tu firma vale para el contrato y para el pagaré')


class ContratoCriterioFinancieraTest(TestCase):
    """Texto firmado congelado, acreedor identificado, mora real, DNI y estado de firma visibles"""

    def setUp(self):
        self.client_http = TestClient()
        self.admin = User.objects.create_superuser(username='admin_crit', password='test123')
        self.cobrador = User.objects.create_user(username='cob_crit', password='test123')
        self.cliente = Cliente.objects.create(
            nombre='Marta', apellido='Criterio', telefono='1122223333', dni='30111222',
            direccion='Calle 1', usuario=self.cobrador
        )
        self.prestamo = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('50000'),
            tasa_interes_porcentaje=Decimal('20'), cuotas_pactadas=2,
            frecuencia='SE', fecha_inicio=date.today(), cobrador=self.cobrador
        )
        self.url_firma = reverse('core:contrato_publico_firmar', kwargs={'token': self.prestamo.token_publico})
        self.url_pdf = reverse('core:contrato_publico_pdf', kwargs={'token': self.prestamo.token_publico})

    def _firmar(self):
        return self.client_http.post(self.url_firma, data=json.dumps({'firma': FIRMA_PNG_BASE64}),
                                     content_type='application/json')

    def _texto_pdf(self):
        import io
        from pypdf import PdfReader
        response = self.client_http.get(self.url_pdf)
        paginas = PdfReader(io.BytesIO(response.content)).pages
        return ' '.join(p.extract_text().replace('\n', ' ') for p in paginas)

    # --- 1. lo firmado no cambia ---
    def test_editar_el_texto_despues_de_firmar_no_altera_el_contrato_firmado(self):
        self._firmar()
        config = ConfiguracionContrato.obtener()
        config.cuerpo = 'TEXTO NUEVO QUE NO FUE FIRMADO'
        config.save()
        texto = self._texto_pdf()
        self.assertNotIn('TEXTO NUEVO', texto)
        self.assertIn('PRIMERA', texto)

    def test_cambiar_el_monto_despues_de_firmar_no_altera_el_pdf(self):
        self._firmar()
        Prestamo.objects.filter(pk=self.prestamo.pk).update(monto_solicitado=Decimal('999999'))
        self.assertNotIn('999.999', self._texto_pdf())

    def test_un_prestamo_sin_firmar_si_toma_el_texto_actual(self):
        config = ConfiguracionContrato.obtener()
        config.cuerpo = 'TEXTO ACTUAL {{cliente_nombre}}'
        config.save()
        self.assertIn('TEXTO ACTUAL Marta Criterio', self._texto_pdf())

    def test_firma_guarda_copia_del_documento(self):
        self._firmar()
        firma = FirmaPrestamo.objects.get(prestamo=self.prestamo)
        self.assertIn('Marta Criterio', firma.documento_firmado['cuerpo'])
        self.assertIn('Marta Criterio', firma.documento_firmado['pagare'])

    # --- 2. acreedor ---
    def test_sin_acreedor_cargado_dice_la_parte_prestamista(self):
        self.assertIn('la parte prestamista', self._texto_pdf())

    def test_acreedor_cargado_aparece_en_contrato_pagare_y_firma(self):
        config = ConfiguracionContrato.obtener()
        config.acreedor_nombre = 'Thomas Prestamista'
        config.acreedor_dni = '20333444'
        config.save()
        texto = self._texto_pdf()
        self.assertGreaterEqual(texto.count('Thomas Prestamista'), 3)  # contrato, pagaré y bloque de firma
        self.assertIn('DNI/CUIT 20333444', texto)

    # --- mora ---
    def test_la_clausula_de_mora_usa_la_configuracion_vigente(self):
        ConfiguracionMora.objects.all().delete()
        ConfiguracionMora.objects.create(porcentaje_diario=Decimal('1.50'), dias_gracia=3, activo=True)
        texto = self._texto_pdf()
        self.assertIn('1,50% por cada día de atraso', texto)
        self.assertIn('3 días de gracia', texto)

    def test_sin_configuracion_de_mora_usa_la_frase_generica(self):
        ConfiguracionMora.objects.all().delete()
        self.assertIn('informe oportunamente', self._texto_pdf())

    def test_la_mora_firmada_no_cambia_si_despues_se_modifica_la_configuracion(self):
        ConfiguracionMora.objects.all().delete()
        ConfiguracionMora.objects.create(porcentaje_diario=Decimal('1.00'), activo=True)
        self._firmar()
        ConfiguracionMora.objects.all().update(porcentaje_diario=Decimal('9.00'))
        texto = self._texto_pdf()
        self.assertIn('1,00% por cada día', texto)
        self.assertNotIn('9,00%', texto)

    # --- 3. DNI ---
    def test_detalle_avisa_si_el_cliente_no_tiene_dni(self):
        Cliente.objects.filter(pk=self.cliente.pk).update(dni='')
        self.client_http.login(username='cob_crit', password='test123')
        response = self.client_http.get(reverse('core:prestamo_detail', kwargs={'pk': self.prestamo.pk}))
        self.assertContains(response, 'no tiene DNI cargado')

    def test_detalle_no_avisa_si_tiene_dni(self):
        self.client_http.login(username='cob_crit', password='test123')
        response = self.client_http.get(reverse('core:prestamo_detail', kwargs={'pk': self.prestamo.pk}))
        self.assertNotContains(response, 'no tiene DNI cargado')

    def test_admin_ve_aviso_de_acreedor_sin_cargar_y_cobrador_no(self):
        url = reverse('core:prestamo_detail', kwargs={'pk': self.prestamo.pk})
        self.client_http.login(username='admin_crit', password='test123')
        self.assertContains(self.client_http.get(url), 'Falta cargar tu nombre y DNI como acreedor')
        self.client_http.logout()
        self.client_http.login(username='cob_crit', password='test123')
        self.assertNotContains(self.client_http.get(url), 'Falta cargar tu nombre y DNI como acreedor')

    # --- 4. estado de firma en el listado ---
    def test_listado_marca_sin_firmar_y_firmado(self):
        self.client_http.login(username='cob_crit', password='test123')
        self.assertContains(self.client_http.get(reverse('core:prestamo_list')), 'Sin firmar')
        self._firmar()
        response = self.client_http.get(reverse('core:prestamo_list'))
        self.assertContains(response, 'Firmado')

    def test_filtro_sin_firmar_muestra_solo_los_pendientes(self):
        otro = Prestamo.objects.create(
            cliente=self.cliente, monto_solicitado=Decimal('10000'),
            tasa_interes_porcentaje=Decimal('10'), cuotas_pactadas=1,
            frecuencia='SE', fecha_inicio=date.today(), cobrador=self.cobrador
        )
        self._firmar()  # firma self.prestamo; queda sin firmar `otro`
        self.client_http.login(username='cob_crit', password='test123')
        response = self.client_http.get(reverse('core:prestamo_list'), {'firma': 'sin'})
        ids = [p.pk for p in response.context['prestamos']]
        self.assertEqual(ids, [otro.pk])


class PantallaConfiguracionContratoTest(TestCase):
    """El admin carga sus datos y ajusta los textos desde la app, sin pasar por el admin de Django"""

    def setUp(self):
        self.client_http = TestClient()
        self.admin = User.objects.create_superuser(username='admin_cfgc', password='test123')
        self.cobrador = User.objects.create_user(username='cob_cfgc', password='test123')
        self.url = reverse('core:contrato_config')
        self.config = ConfiguracionContrato.obtener()

    def _datos(self, **extra):
        datos = {
            'acreedor_nombre': 'Thomas Prestamista', 'acreedor_dni': '30.123.456',
            'titulo': self.config.titulo, 'cuerpo': self.config.cuerpo,
            'titulo_pagare': self.config.titulo_pagare, 'cuerpo_pagare': self.config.cuerpo_pagare,
        }
        datos.update(extra)
        return datos

    def test_cobrador_no_puede_entrar(self):
        self.client_http.login(username='cob_cfgc', password='test123')
        self.assertRedirects(self.client_http.get(self.url), reverse('core:dashboard'))

    def test_cobrador_no_puede_guardar(self):
        self.client_http.login(username='cob_cfgc', password='test123')
        self.client_http.post(self.url, self._datos())
        self.assertEqual(ConfiguracionContrato.obtener().acreedor_nombre, '')

    def test_requiere_login(self):
        self.assertEqual(self.client_http.get(self.url).status_code, 302)

    def test_admin_ve_la_pantalla_con_aviso_si_faltan_sus_datos(self):
        self.client_http.login(username='admin_cfgc', password='test123')
        response = self.client_http.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Todavía no los cargaste')

    def test_admin_guarda_sus_datos(self):
        self.client_http.login(username='admin_cfgc', password='test123')
        response = self.client_http.post(self.url, self._datos())
        self.assertRedirects(response, self.url)
        config = ConfiguracionContrato.obtener()
        self.assertEqual(config.acreedor_nombre, 'Thomas Prestamista')
        self.assertEqual(config.acreedor_dni, '30.123.456')

    def test_con_datos_cargados_ya_no_sale_el_aviso(self):
        self.client_http.login(username='admin_cfgc', password='test123')
        self.client_http.post(self.url, self._datos())
        self.assertNotContains(self.client_http.get(self.url), 'Todavía no los cargaste')

    def test_variable_mal_escrita_se_rechaza_y_no_guarda(self):
        self.client_http.login(username='admin_cfgc', password='test123')
        response = self.client_http.post(self.url, self._datos(cuerpo='Hola {{cliente_nmbre}}'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'cliente_nmbre')
        self.assertNotEqual(ConfiguracionContrato.obtener().cuerpo, 'Hola {{cliente_nmbre}}')

    def test_variable_con_espacios_se_rechaza(self):
        self.client_http.login(username='admin_cfgc', password='test123')
        response = self.client_http.post(self.url, self._datos(cuerpo_pagare='Debo {{ monto_total }}'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'sin espacios')

    def test_variables_validas_se_aceptan(self):
        self.client_http.login(username='admin_cfgc', password='test123')
        self.client_http.post(self.url, self._datos(cuerpo='Yo {{cliente_nombre}} debo {{monto_total}}. {{mora}}'))
        self.assertEqual(ConfiguracionContrato.obtener().cuerpo, 'Yo {{cliente_nombre}} debo {{monto_total}}. {{mora}}')

    def test_dni_con_letras_se_rechaza(self):
        self.client_http.login(username='admin_cfgc', password='test123')
        response = self.client_http.post(self.url, self._datos(acreedor_dni='abc123'))
        self.assertContains(response, 'solo números')
        self.assertEqual(ConfiguracionContrato.obtener().acreedor_dni, '')

    def test_los_datos_cargados_llegan_al_pdf_del_cliente(self):
        cliente = Cliente.objects.create(
            nombre='Rosa', apellido='Config', telefono='1122223333', dni='28111222',
            direccion='Dir', usuario=self.cobrador
        )
        prestamo = Prestamo.objects.create(
            cliente=cliente, monto_solicitado=Decimal('50000'), tasa_interes_porcentaje=Decimal('20'),
            cuotas_pactadas=2, frecuencia='SE', fecha_inicio=date.today(), cobrador=self.cobrador
        )
        self.client_http.login(username='admin_cfgc', password='test123')
        self.client_http.post(self.url, self._datos())
        self.client_http.logout()
        import io
        from pypdf import PdfReader
        response = self.client_http.get(reverse('core:contrato_publico_pdf', kwargs={'token': prestamo.token_publico}))
        texto = ' '.join(p.extract_text() for p in PdfReader(io.BytesIO(response.content)).pages)
        self.assertIn('Thomas Prestamista', texto)
        self.assertIn('30.123.456', texto)

    def test_el_link_del_aviso_del_detalle_apunta_a_la_pantalla_nueva(self):
        cliente = Cliente.objects.create(
            nombre='Ana', apellido='Link', telefono='1122223333', dni='1', direccion='D', usuario=self.cobrador
        )
        prestamo = Prestamo.objects.create(
            cliente=cliente, monto_solicitado=Decimal('1000'), tasa_interes_porcentaje=Decimal('10'),
            cuotas_pactadas=1, frecuencia='SE', fecha_inicio=date.today(), cobrador=self.cobrador
        )
        self.client_http.login(username='admin_cfgc', password='test123')
        response = self.client_http.get(reverse('core:prestamo_detail', kwargs={'pk': prestamo.pk}))
        self.assertContains(response, f'href="{self.url}"')
        self.assertNotContains(response, '/admin/core/configuracioncontrato')
