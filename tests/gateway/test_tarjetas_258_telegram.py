"""Recepción de PDF de Telegram y encolado común, sin Telegram ni PostgreSQL reales."""
import asyncio
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

# Este flujo se prueba aislado del arranque del adaptador y sus dependencias de medios.
# Se carga por ruta con un nombre de módulo único, sin tocar sys.path, como
# tests/gateway/_plugin_adapter_loader.py; así respeta la guardia del conftest.
_RUTA_FLUJO = Path(__file__).resolve().parents[2] / 'plugins' / 'platforms' / 'telegram' / 'tarjetas_flow.py'
_SPEC = importlib.util.spec_from_file_location('plugin_telegram_tarjetas_flow_258', _RUTA_FLUJO)
_FLUJO = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _FLUJO
_SPEC.loader.exec_module(_FLUJO)
TarjetasFlow = _FLUJO.TarjetasFlow


def test_junta_documentos_reconoce_repetido_y_confirma_una_sola_vez(tmp_path):
    async def escenario():
        flow = TarjetasFlow(tmp_path, 'python')
        query = SimpleNamespace(answer=AsyncMock())
        bot = SimpleNamespace(send_message=AsyncMock())
        adapter = SimpleNamespace(_bot=bot, _is_user_authorized_from_message=Mock(return_value=True))
        await flow.callback(adapter, query, 'tj:start', 10, None, 10)
        for numero in (1, 2, 2, 3):
            mensaje = SimpleNamespace(chat=SimpleNamespace(id=10, type='private'),
                from_user=SimpleNamespace(id=10), document=SimpleNamespace(
                    file_id=str(numero), file_unique_id=str(numero), file_size=12, file_name='sintetico.pdf'))
            assert await flow.document(adapter, mensaje)
        assert len(flow.pendientes[(10,10)].archivos) == 3
        assert any('ya está en la carga' in call.kwargs['text'] for call in bot.send_message.await_args_list)
        flow._procesar = AsyncMock()
        await flow.callback(adapter, query, 'tj:procesar', 10, None, 10)
        await flow.callback(adapter, query, 'tj:procesar', 10, None, 10)
        await asyncio.gather(*flow.tareas)
        flow._procesar.assert_awaited_once_with(adapter, 10, None, 10, (('1',12),('2',12),('3',12)))

    asyncio.run(escenario())


def test_entrega_solo_el_excel_del_pedido_verificado(tmp_path, monkeypatch):
    async def escenario():
        import hashlib
        flujo = TarjetasFlow(tmp_path, 'python')
        bot = SimpleNamespace(send_message=AsyncMock())
        send = AsyncMock()
        adapter = SimpleNamespace(_bot=bot, send_document=send)
        monkeypatch.setenv('CONTABOT_CLIENTES_ROOT', str(tmp_path))
        datos = b'XLSX de prueba'
        (tmp_path / 'resultado.xlsx').write_bytes(datos)
        estado = {'estado':'terminado', 'ruta':'resultado.xlsx', 'sha256':hashlib.sha256(datos).hexdigest(),
                  'resultado':{'resumenes':3,'duplicados':1,'revisar':0,'conceptos_nuevos':[]}}
        await flujo._resultado(adapter, 10, None, estado)
        send.assert_awaited_once()
        assert send.await_args.kwargs['file_name'] == 'liquidaciones-de-tarjetas.xlsx'
        estado['sha256'] = '0'*64
        with pytest.raises(RuntimeError, match='archivo_alterado'):
            await flujo._resultado(adapter, 10, None, estado)
        send.assert_awaited_once()

    asyncio.run(escenario())


def test_usa_release_del_servicio_cuando_el_perfil_no_define_el_proyecto(tmp_path, monkeypatch):
    cola = tmp_path / 'scripts/bancos/tarjetas/telegram_cola.py'
    cola.parent.mkdir(parents=True)
    cola.write_text('print("null")\n')
    monkeypatch.setenv('CONTABOT_PROJECT_DIR', str(tmp_path))
    flow = TarjetasFlow(None, sys.executable)
    assert flow.script == cola
    assert asyncio.run(flow._ejecutar('estado', 10)) is None

    configurado = tmp_path / 'estudio'
    assert TarjetasFlow(configurado, sys.executable).script.is_relative_to(configurado)
