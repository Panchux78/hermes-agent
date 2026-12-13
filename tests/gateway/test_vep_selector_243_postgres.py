"""VEP's Telegram offer against the migrated PostgreSQL sandbox of the panel gate."""
import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import psycopg
from psycopg.rows import dict_row
import pytest
from telegram import Update

from plugins.platforms.telegram.vencimientos_flow import VencimientosFlow
from tests.gateway.test_telegram_selector_matrix import ENTRIES, Harness


def cuit(cid):
    first = f'20{99000000 + cid:08}'
    total = sum(int(digit) * factor for digit, factor in zip(first, (5, 4, 3, 2, 7, 6, 5, 4, 3, 2)))
    check = (11 - total % 11) % 11
    return first + str(9 if check == 10 else check)


@pytest.fixture
def db():
    socket = Path(os.environ.get('PGHOST', ''))
    directory = socket.parent
    if (not socket.is_absolute() or socket.resolve() != socket or not socket.is_dir()
            or not directory.name.startswith('contabot-panel-acceptance-')
            or directory.stat().st_uid != os.geteuid() or directory.stat().st_mode & 0o077):
        pytest.fail('La prueba requiere el socket privado del PostgreSQL del gate')
    with psycopg.connect(host=str(socket), user='postgres', dbname='contabot', options='', row_factory=dict_row) as conn:
        cluster = conn.execute("SELECT inet_server_addr() IS NULL AS local, current_setting('data_directory') AS path").fetchone()
        if not cluster['local'] or not Path(cluster['path']).resolve().is_relative_to(directory):
            pytest.fail('La base no pertenece al clúster efímero del gate')
        try:
            conn.execute("""INSERT INTO console.tbl_estudios (id_estudio,nombre) OVERRIDING SYSTEM VALUE
                            VALUES (31,'Estudio sintético 31'), (32,'Estudio sintético 32')""")
            for user, study, role, actor, assigned in (
                (701, 31, 2, 42, False), (702, 32, 2, 43, False), (703, None, 1, 44, False),
                (704, 31, 3, 45, True), (705, 31, 4, 46, False),
            ):
                conn.execute("""INSERT INTO console.tbl_usuarios
                                (id_usuario,id_estudio,id_rol,email,hash_contrasena,telegram_id,solo_asignados)
                                OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,%s,'$argon2id$fixture',%s,%s)""",
                             (user, study, role, f'usuario{user}@example.test', actor, assigned))
            candidates = [(101, 31, 'Margen local A', 'alias-local'), (102, 31, 'Margen local B', 'margen-b'),
                          (103, 31, 'Apertura local', 'cartera'), (201, 32, 'Margen de otro estudio', 'alias-ajeno')]
            candidates.extend((cid, 32, f'Cartera A {cid:03}', f'cartera-ajena-{cid}') for cid in range(202, 215))
            candidates.extend((cid, 31, f'Cartera B {cid:03}', f'cartera-local-{cid}') for cid in range(301, 356))
            for cid, study, name, slug in candidates:
                conn.execute("""INSERT INTO public.tbl_contribuyentes
                                (id_contribuyente,id_estudio,nombre_legal,slug,cuit)
                                OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,%s,%s)""", (cid, study, name, slug, cuit(cid)))
            conn.execute("""INSERT INTO console.tbl_usuarios_contribuyentes(id_usuario,id_estudio,id_contribuyente)
                            VALUES (704,31,101)""")
            conn.execute('SET CONSTRAINTS ALL IMMEDIATE')
            conn.execute('SET LOCAL ROLE contabot_router_runtime')
            yield conn
        finally:
            conn.rollback()


def bind_actor(db, actor, channel='telegram'):
    db.execute("SELECT set_config('contabot.actor',%s,true),set_config('contabot.canal',%s,true)", (str(actor), channel))


def lookup(db, actor, term):
    return db.execute('SELECT * FROM console.fn_vep_mes_buscar_telegram(%s,%s)', (actor, term)).fetchall()


def test_postgres_filters_study_portfolio_and_actor_before_the_cap(db):
    bind_actor(db, 42)
    general = db.execute("SELECT id_contribuyente FROM console.fn_buscar_contribuyente_telegram(44,'cartera')").fetchall()
    assert [row['id_contribuyente'] for row in general] == [103, *range(202, 213)]
    assert [row['id'] for row in lookup(db, 42, 'cartera')] == list(range(301, 351))
    assert lookup(db, 42, 'alias-ajeno') == []
    assert lookup(db, 42, cuit(201)) == []
    assert lookup(db, 42, '   ') == []
    assert lookup(db, 43, 'margen') == []
    bind_actor(db, 43)
    assert [row['id'] for row in lookup(db, 43, 'margen')] == [201]
    bind_actor(db, 44)
    assert lookup(db, 44, 'margen') == []  # An administrator without a study cannot use VEP.
    bind_actor(db, 45)
    assert [row['id'] for row in lookup(db, 45, 'margen')] == [101]
    bind_actor(db, 46)
    blocked = lookup(db, 46, 'cartera')
    assert len(blocked) == 12 and all(not row['elegible'] and row['motivo'] for row in blocked)
    bind_actor(db, 42, 'prueba')
    assert lookup(db, 42, 'margen') == []


def test_sdk_vep_short_offer_masks_cuit_and_uses_the_database_reason(db, monkeypatch, tmp_path):
    class SdkHarness(Harness):
        def update(self, *, text=None, callback=None):
            self.step += 1
            actor = {'id': self.user.id, 'first_name': 'Prueba', 'is_bot': False}
            message = {'message_id': self.step, 'date': 1, 'chat': {'id': self.user.id, 'type': 'private'},
                       'from': actor, 'text': text or 'Botonera'}
            body = {'update_id': self.step}
            if callback:
                body['callback_query'] = {'id': str(self.step), 'from': actor, 'message': message,
                                          'chat_instance': 'ficticio', 'data': callback}
            else:
                body['message'] = message
            bot = SimpleNamespace(send_message=self.send, edit_message_text=self.send, answer_callback_query=self.answer)
            return Update.de_json(body, bot)

        async def answer(self, callback_query_id, text=None, **_):
            if text:
                self.ack.append(text)

        async def click(self, data):
            await self.adapter._handle_callback_query(self.update(callback=data), SimpleNamespace())

        async def type(self, text):
            await self.adapter._handle_text_message(self.update(text=text), SimpleNamespace(bot=self.adapter._bot))

    entry = next(entry for entry in ENTRIES if entry.key == 'vep')
    h = SdkHarness(monkeypatch, tmp_path, entry)

    def query(sql):
        assert 'fn_vep_mes_buscar_telegram(' in sql or any(f"'{a}'" in sql for a in ('recientes', 'config'))
        return [json.loads(next(iter(row.values()))) for row in db.execute(sql)]

    monkeypatch.setattr(VencimientosFlow, '_query', staticmethod(query))

    async def scenario():
        bind_actor(db, 42)
        await h.open()
        await h.type('margen')
        markup = h.messages[-1][1]
        labels = [btn.text for row in markup.inline_keyboard for btn in row]
        assert set(h.subjects()) == {101, 102}
        assert any('20-******-' in label for label in labels)
        assert 'otro estudio' not in str(h.messages)
        await h.type('alias-ajeno')
        assert not h.subjects() and 'No encontré' in h.messages[-1][0]
        await h.type(cuit(201))
        assert not h.subjects() and 'No encontré' in h.messages[-1][0]
        assert all('otro estudio' not in text for text, _ in h.messages)

        await h.type('alias-local')
        await h.click('vm:buscar')
        await h.type(cuit(102))
        assert h.accepted == [101, 102]

        h.user.id = 46
        bind_actor(db, 46)
        await h.click('vm:buscar')
        await h.type('margen')
        assert not h.subjects()
        assert 'Tu usuario no tiene permiso para ejecutar VEP del mes.' in h.messages[-1][0]
        assert 'Margen local A' in h.messages[-1][0] and 'otro estudio' not in h.messages[-1][0]
        nonce = h.flow.sesiones[46]['selector_nonce']
        await h.click(f'vm:select:{nonce}:101')
        assert h.accepted == [101, 102]
        h.adapter._enqueue_text_event.assert_not_called()

    real_operar = h.flow.operar

    async def operar(actor, accion, **datos):
        if accion == 'iniciar':
            h.accepted.append(datos['cliente'])
            return {'id': 1}
        return await real_operar(actor, accion, **datos)

    h.flow.operar = operar
    asyncio.run(scenario())
