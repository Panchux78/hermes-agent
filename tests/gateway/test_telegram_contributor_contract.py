"""Acceptance checks for the shared Telegram contributor selector (#243)."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from plugins.platforms.telegram.apocrifos_flow import ApocrifosFlow
from plugins.platforms.telegram.contributor_selector import ContributorOffer, Lote
from plugins.platforms.telegram.vep_mes_flow import VepMesFlow


ROWS = [
    {'id': 71, 'nombre': 'Ejemplo Norte', 'cuit': '20000000001', 'slug': 'prueba-verde'},
    {'id': 72, 'nombre': 'Ejemplo Sur', 'cuit': '20000000002', 'elegible': False, 'motivo': 'Falta habilitación.'},
]


def test_batch_filters_alias_and_shows_block_reason_without_offering_it():
    lote = Lote.desde_filas('sesion', ROWS)
    lote.filtrar('verde')
    assert [r['id'] for r in lote.visibles] == [71]
    lote.accion('t', '71')
    assert 'ya estaba' in lote.texto('Contribuyentes')
    lote.filtrar('ejemplo')
    assert 'Falta habilitación.' in lote.texto('Contribuyentes')
    assert not any(btn.callback_data.endswith(':72') for row in lote.teclado('cd').inline_keyboard for btn in row)
    lote.accion('a')
    assert [r['id'] for r in lote.elegidos] == [71]
    lote.filtrar('ninguno')
    assert lote.visibles == [] and 'No encontré' in lote.texto('Contribuyentes')


def test_mixed_offer_keeps_identity_decision_with_user():
    offer = ContributorOffer.from_rows(ROWS)
    assert offer.status == 'multiple' and offer.single is None
    assert 'Falta habilitación.' in offer.message and offer.pick(72) is None
    assert ContributorOffer.from_rows([ROWS[1]]).status == 'unavailable'


def test_apocrifos_batch_consumes_repeated_unmatched_and_listo_before_period():
    async def scenario():
        flow = ApocrifosFlow()
        adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock()))
        q = SimpleNamespace(answer=AsyncMock())
        scope = MagicMock()
        scope.search.side_effect = [ROWS, [], [ROWS[0]], [ROWS[0]]]
        scope.by_id.return_value = [ROWS[0]]
        flow._scope = lambda: scope
        flow._write = MagicMock()
        assert await flow.callback(adapter, q, 'apo:uno', 42, None, '42')
        state = next(iter(flow.states.values()))
        assert await flow.callback(adapter, q, f'apo:varios:{state.nonce}', 42, None, '42')
        msg = SimpleNamespace(chat_id=42, from_user=SimpleNamespace(id=42), reply_text=AsyncMock())
        msg.text = 'ejemplo'
        assert await flow.text(adapter, msg)
        assert 'Falta habilitación.' in msg.reply_text.await_args.args[0]
        assert not state.selected_clients
        msg.text = 'sin coincidencias'
        assert await flow.text(adapter, msg)
        assert await flow.text(adapter, msg)
        msg.text = 'prueba-verde'
        assert await flow.text(adapter, msg)
        assert len(state.selected_clients) == 1
        assert 'ya estaba' in adapter._bot.send_message.await_args.kwargs['text']
        msg.text = 'LISTO'
        assert await flow.text(adapter, msg)
        assert state.stage == 'periodo'
        flow._write.assert_not_called()
    asyncio.run(scenario())


def test_vep_search_keeps_control_of_unreplied_text_with_blocked_homonym():
    async def scenario():
        flow = VepMesFlow()
        flow.directorio._search = MagicMock(return_value=ROWS)
        flow.operar = AsyncMock(side_effect=[[{'cid': 71, 'nombre': ROWS[0]['nombre']}], []])
        msg = SimpleNamespace(chat=SimpleNamespace(type='private', id=42), reply_to_message=None,
                              from_user=SimpleNamespace(id=42), reply_text=AsyncMock())
        q = SimpleNamespace(message=msg, from_user=msg.from_user, answer=AsyncMock())
        await flow.callback(q, 'vm:buscar')
        msg.text = 'ejemplo'
        assert await flow.text(msg)
        offer = flow.sesiones[42]['oferta']
        assert offer.status == 'multiple' and offer.pick(72) is None
        assert len(flow.operar.await_args_list) == 2
        msg.text = 'Cancelar'
        flow.menu = AsyncMock()
        assert await flow.text(msg)
        flow.menu.assert_awaited_once()
    asyncio.run(scenario())


def test_adapter_routes_selection_before_generic_messages_and_uses_latest_selector():
    from plugins.platforms.telegram.adapter import TelegramAdapter

    async def scenario():
        adapter = TelegramAdapter.__new__(TelegramAdapter)
        key = '42::42'
        old = SimpleNamespace(_key=lambda *_: key, states={key: SimpleNamespace(stage='search', created_at=1)},
                              text=AsyncMock(return_value=True))
        new = SimpleNamespace(_key=lambda *_: key, states={key: SimpleNamespace(stage='search', created_at=2)},
                              text=AsyncMock(return_value=True))
        adapter._vencimientos_flow, adapter._constancias_flow = old, new
        adapter._is_user_authorized_from_message = lambda _: True
        adapter.consume_vault_code_reply = AsyncMock(return_value=False)
        adapter._gate_or_observe = MagicMock(side_effect=AssertionError('Texto desviado a charla'))
        adapter._enqueue_text_event = MagicMock(side_effect=AssertionError('Texto encolado para el agente'))
        msg = SimpleNamespace(chat_id=42, from_user=SimpleNamespace(id=42), text='ejemplo')
        adapter._effective_update_message = lambda _: msg
        await adapter._handle_text_message(SimpleNamespace(update_id=12), SimpleNamespace(bot=None))
        new.text.assert_awaited_once_with(adapter, msg)
        old.text.assert_not_awaited()
        assert not old.states
        adapter._enqueue_text_event.assert_not_called()
    asyncio.run(scenario())


def test_apocrifos_batch_requires_period_confirmation_and_sends_each_id_once():
    async def scenario():
        flow = ApocrifosFlow()
        adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock()))
        q = SimpleNamespace(answer=AsyncMock())
        scope = MagicMock()
        scope.search.side_effect = [[ROWS[0]], [ROWS[0]], [dict(ROWS[0], id=73, nombre='Tercera')]]
        flow._scope = lambda: scope
        flow._write = MagicMock(return_value=[{'id': 71, 'respuesta': {'id_revision': 1}},
                                              {'id': 73, 'respuesta': {'error': 'en_curso'}}])
        await flow.callback(adapter, q, 'apo:uno', 42, None, '42')
        state = next(iter(flow.states.values()))
        await flow.callback(adapter, q, f'apo:varios:{state.nonce}', 42, None, '42')
        msg = SimpleNamespace(chat_id=42, from_user=SimpleNamespace(id=42), reply_text=AsyncMock(), message_id=29)
        for text in ('ejemplo', 'prueba-verde', 'tercera', 'LISTO', '09/2026'):
            msg.text = text
            assert await flow.text(adapter, msg, update_id=31)
        flow._write.assert_not_called()
        confirm = f'apo:period:yes:{state.period_candidate.nonce}'
        await flow.callback(adapter, q, confirm, 42, None, '42')
        await flow.callback(adapter, q, confirm, 42, None, '42')
        assert flow._write.call_count == 1
        assert 'ARRAY[71,73]::bigint[]' in flow._write.call_args.args[0]
        assert 'ya hay una revisión en curso' in msg.reply_text.await_args.args[0]
    asyncio.run(scenario())


def test_shared_listo_button_advances_portal_without_queuing_and_cannot_be_replayed():
    from plugins.platforms.telegram.portal_iva_flow import FlowState, PortalIvaFlow

    async def scenario():
        flow = PortalIvaFlow()
        adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock()))
        q = SimpleNamespace(answer=AsyncMock())
        state = FlowState(user_id='42', nonce='a'*10, stage='batch_clients', operation='descargar-lote')
        flow.states[flow._key(42, None, '42')] = state
        flow._write = MagicMock()
        await flow._select(adapter, 42, None, state, dict(ROWS[0], study_id=1))
        keyboard = adapter._bot.send_message.await_args.kwargs['reply_markup']
        done = keyboard.inline_keyboard[0][0]
        assert done.callback_data == f'pi:lc:{state.nonce}' and 'Listo (1)' in done.text
        await flow.callback(adapter, q, done.callback_data, 42, None, '42')
        assert state.stage == 'batch_period'
        sent = adapter._bot.send_message.await_count
        await flow.callback(adapter, q, done.callback_data, 42, None, '42')
        assert adapter._bot.send_message.await_count == sent
        flow._write.assert_not_called()
    asyncio.run(scenario())
