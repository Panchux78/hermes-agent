"""Lista mensual de VEP en un chat privado, con el mismo informe que el panel."""
from __future__ import annotations
import asyncio
from datetime import datetime
from decimal import Decimal
import json
import re
import secrets
from subprocess import TimeoutExpired
from time import monotonic
from zoneinfo import ZoneInfo
from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup
from .contabot_compartido import cargar
from .contributor_selector import CONTRIBUTOR_PROMPT, ContributorOffer, include_unavailable, selection_command
from .fiscal_scope import InvalidCuit, validate_search_term
from .vencimientos_flow import VencimientosFlow

GRUPOS={'ganancias':'Ganancias · anticipos','bienes':'Bienes Personales','iva':'IVA','f931':'F.931'}

def botones(opciones):
    return InlineKeyboardMarkup([[InlineKeyboardButton(etiqueta,callback_data='vm:'+accion)] for etiqueta,accion in opciones])

class VepMesFlow:
    def __init__(self):
        self.sesiones={}
        self.directorio = VencimientosFlow()

    async def operar(self,actor,accion,**datos):
        def ejecutar():
            literal=VencimientosFlow._literal(json.dumps(datos,ensure_ascii=False))
            sql=f"SELECT json_build_object('r',console.fn_vep_mes_telegram({int(actor)},'{accion}',{literal}::jsonb))::text"
            return VencimientosFlow._query(sql)[0]['r']
        resultado=await asyncio.to_thread(ejecutar)
        if resultado is None:
            raise ValueError('fuera_del_estudio')
        return resultado

    async def menu(self,msg,s,actor):
        self.cancelar_entrada(actor)
        recientes=await self.operar(actor,'recientes')
        cfg=await self.operar(actor,'config')
        opciones=[('Elegir mes','mes'),('Consultar ARCA','buscar')]
        opciones.extend((f"{r['mes']} · Consulta #{r['id']}",f"ver:{r['id']}:0") for r in recientes[:5])
        if cfg['editable']:
            opciones.append(('Preferencias del estudio','config'))
        await msg.reply_text(f"VEP del mes · {s['mes']}",reply_markup=botones(opciones))

    async def config(self,msg,s):
        cfg=s['config']
        opciones=[(('✓ ' if g in cfg['impuestos'] else '')+v,'grupo:'+g) for g,v in GRUPOS.items()]
        opciones.extend([(f"Día del mes: {cfg['dia']}",'dia'),('Guardar preferencias','guardar'),('Volver','start')])
        await msg.reply_text('Preferencias del estudio. La generación automática está desactivada.',reply_markup=botones(opciones))

    async def resultado(self,msg,actor,jid,pagina,descargar=False):
        datos=await self.operar(actor,'leer',id=jid)
        motor=cargar('contabot_vep_mes')
        informe=await asyncio.to_thread(motor.informe,datos)
        pendientes=informe['pendientes']
        if descargar and not pendientes:
            libro=await asyncio.to_thread(motor.excel,informe)
            await msg.reply_document(document=libro,filename=f"VEP-{informe['mes']}.xlsx")
            return
        entradas = [(f['seccion'], f) for f in informe['filas']]
        entradas.extend(('F.931 informativo', f) for f in informe.get('informativas', []))
        entradas.extend(('Aviso', a) for a in informe.get('avisos', []))
        pagina=max(0,min(pagina,(len(entradas)-1)//6))
        lineas=[f"VEP del mes · {informe['mes']} · Consulta #{jid}"]
        if pendientes:
            lineas.append(f'Consultas pendientes en ARCA: {pendientes}')
        for seccion, f in entradas[pagina*6:pagina*6+6]:
            valor = f.get('importe')
            imp = f'$ {motor.importe_argentino(Decimal(valor))}' if valor is not None else ''
            numero = f.get('numero')
            datos = (f['cliente'], f.get('impuesto'), f.get('periodo'), f.get('concepto'), f.get('cuota'),
                     imp, f.get('fecha'), f'VEP {numero}' if numero else '',
                     f.get('estado'), f['motivo'])
            lineas.append(seccion + ' · ' + ' · '.join(str(x)[:100] for x in datos if x)[:530])
        opciones=[]
        if pagina:
            opciones.append(('Anterior',f'ver:{jid}:{pagina-1}'))
        if (pagina+1)*6<len(entradas):
            opciones.append(('Siguiente',f'ver:{jid}:{pagina+1}'))
        opciones.append(('Actualizar',f'ver:{jid}:{pagina}') if pendientes else ('Descargar Excel',f'excel:{jid}'))
        opciones.append(('Volver','start'))
        await msg.reply_text('\n\n'.join(lineas),reply_markup=botones(opciones))

    async def callback(self,query,data):
        msg=query.message; actor=query.from_user.id
        if msg.chat.type!='private' or msg.chat.id!=actor:
            await query.answer()
            return
        accion=data[3:]
        s=self.sesiones.get(actor)
        if accion.startswith(('select:', 'cancel:')):
            parts = accion.split(':', 2)
            if (not s or s.get('campo') != 'buscar' or s['hasta'] < monotonic()
                    or parts[1] != s.get('selector_nonce')):
                await query.answer('Esta selección ya no está vigente. Volvé a buscar.')
                return
        await query.answer()
        if not s or s['hasta']<monotonic() or accion=='start':
            s=self.sesiones[actor]={'mes':datetime.now(ZoneInfo('America/Argentina/Buenos_Aires')).strftime('%Y-%m'),
                                    'campo':None,'hasta':monotonic()+900}
        if not accion.startswith(('select:', 'cancel:')):
            self.cancelar_entrada(actor)
            s['hasta']=monotonic()+900
        try:
            if accion=='start':
                await self.menu(msg,s,actor)
            elif accion=='mes' or accion.startswith('mes:'):
                meses=await self.operar(actor,'meses')
                if accion[4:] in meses:
                    s['mes']=accion[4:]
                    await self.menu(msg,s,actor)
                else:
                    await msg.reply_text('Elegí el mes de la agenda.',reply_markup=botones([(m,'mes:'+m) for m in meses]))
            elif accion == 'buscar':
                nonce = secrets.token_hex(5)
                started = monotonic()
                s.update(campo='buscar', selector_nonce=nonce, selector_started=started,
                         oferta=ContributorOffer.from_rows([]))
                entrada = await msg.reply_text(
                    CONTRIBUTOR_PROMPT, reply_markup=botones([('✕  Cancelar', f'cancel:{nonce}')])
                )
                if s.get('selector_started') == started:
                    s['prompt'] = entrada.message_id
            elif accion == 'dia':
                entrada=await msg.reply_text('Día del mes (1 a 31)',reply_markup=ForceReply(selective=True))
                s.update(campo='dia',prompt=entrada.message_id)
            elif accion.startswith('select:'):
                choice = re.fullmatch(r'select:([0-9a-f]{10}):([0-9]+)', accion)
                if (choice and self.sesiones.get(actor) is s and s.get('campo') == 'buscar'
                        and choice[1] == s.get('selector_nonce') and s['oferta'].pick(int(choice[2]))):
                    await self._iniciar_cliente(msg, actor, s, int(choice[2]))
            elif accion.startswith('cancel:'):
                if (self.sesiones.get(actor) is s and s.get('campo') == 'buscar'
                        and accion == f"cancel:{s.get('selector_nonce')}"):
                    await self.menu(msg, s, actor)
            elif re.fullmatch(r'ver:\d+:\d+',accion):
                _,jid,pagina=accion.split(':')
                await self.resultado(msg,actor,int(jid),int(pagina))
            elif re.fullmatch(r'excel:\d+',accion):
                await self.resultado(msg,actor,int(accion.split(':')[1]),0,True)
            elif accion=='config':
                s['config']=await self.operar(actor,'config')
                if s['config']['editable']:
                    await self.config(msg,s)
            elif accion.startswith('grupo:') and accion[6:] in GRUPOS and 'config' in s:
                g=accion[6:]; grupos=s['config']['impuestos']
                if g in grupos:
                    grupos.remove(g)
                else:
                    grupos.append(g)
                await self.config(msg,s)
            elif accion=='guardar' and 'config' in s:
                cfg=s['config']
                await self.operar(actor,'guardar',dia=cfg['dia'],impuestos=cfg['impuestos'])
                await msg.reply_text('Preferencias guardadas.')
                await self.menu(msg,s,actor)
            else:
                await self.menu(msg,s,actor)
        except (RuntimeError,ValueError,KeyError):
            await msg.reply_text('No se pudo completar la consulta para tu estudio.',reply_markup=botones([('Volver','start')]))

    def cancelar_entrada(self, actor):
        if s := self.sesiones.get(actor):
            for key in ('campo', 'prompt', 'selector_nonce', 'selector_started', 'oferta'):
                s.pop(key, None)

    async def _iniciar_cliente(self, msg, actor, state, cid):
        self.cancelar_entrada(actor)
        r = await self.operar(actor, 'iniciar', mes=state['mes'], cliente=cid)
        await self.resultado(msg, actor, r['id'], 0)

    async def _buscar(self, msg, actor, state):
        term = selection_command(msg.text)
        if term == 'cancelar':
            await self.menu(msg, state, actor)
            return
        if not term or term == 'listo':
            await msg.reply_text(CONTRIBUTOR_PROMPT)
            return
        nonce = secrets.token_hex(5)
        state.update(selector_nonce=nonce, oferta=ContributorOffer.from_rows([]))
        try:
            query = validate_search_term(msg.text)[:100]
            rows = await self._clientes(actor, query)
        except InvalidCuit:
            await msg.reply_text('El CUIT no es válido. Revisalo y escribilo de nuevo.',
                                 reply_markup=botones([('✕  Cancelar', f'cancel:{nonce}')]))
            return
        except (RuntimeError, ValueError):
            await msg.reply_text('No se pudo leer la cartera. Probá nuevamente.',
                                 reply_markup=botones([('✕  Cancelar', f'cancel:{nonce}')]))
            return
        if self.sesiones.get(actor) is not state or state.get('selector_nonce') != nonce:
            return
        if state['hasta'] < monotonic():
            return
        offer = ContributorOffer.from_rows(rows, allow_missing_cuit=True)
        state['oferta'] = offer
        if offer.single is not None:
            await self._iniciar_cliente(msg, actor, state, int(offer.single['id']))
        else:
            await msg.reply_text(offer.message, reply_markup=offer.keyboard(
                callback_prefix='vm', nonce=nonce, cancel_text='✕  Cancelar'))

    async def _clientes(self, actor, query):
        # Preserve VEP's own scope, order and limit before supplementing by CUIT or alias.
        clientes = await self.operar(actor, 'clientes', q=query)
        try:
            visible = await asyncio.to_thread(self.directorio._search, actor, query)
        except (RuntimeError, TimeoutExpired):
            visible = []
        by_id = {int(row['id']): row for row in visible}
        eligible = []
        for row in clientes:
            cid = int(row['cid'])
            metadata = by_id.pop(cid, {})
            eligible.append(dict(metadata, id=cid, nombre=row['nombre'], cuit=metadata.get('cuit')))
        if len(eligible) == 50:
            return eligible
        unavailable = []
        for cid, row in by_id.items():
            matching = await self.operar(actor, 'clientes', q=str(cid))
            if any(int(candidate['cid']) == cid for candidate in matching):
                if len(eligible) < 50:
                    eligible.append(row)
            else:
                unavailable.append(row)
        return include_unavailable(eligible, unavailable, 'Fuera del alcance de VEP del mes para tu estudio.')

    def entrada_pendiente(self, msg):
        actor = msg.from_user.id if msg.from_user else None
        state = self.sesiones.get(actor)
        if not state or not state.get('campo') or msg.chat.type != 'private' or msg.chat.id != actor:
            return None
        if msg.reply_to_message is not None:
            return state if msg.reply_to_message.message_id == state.get('prompt') else None
        value = (msg.text or '').strip()
        return state if state['campo'] == 'buscar' and value and not value.startswith('/') else None

    async def text(self, msg, *, solo_preferencia=False):
        state = self.entrada_pendiente(msg)
        if state is None or state['hasta'] < monotonic():
            return False
        actor = msg.from_user.id
        if state['campo'] == 'buscar':
            if solo_preferencia:
                return False
            try:
                await self._buscar(msg, actor, state)
            except (RuntimeError, ValueError, KeyError):
                await msg.reply_text('No se pudo completar la consulta para tu estudio.',
                                     reply_markup=botones([('Volver', 'start')]))
            return True
        value = (msg.text or '').strip()
        self.cancelar_entrada(actor)
        if re.fullmatch(r'\d{1,2}', value) and 1 <= int(value) <= 31 and 'config' in state:
            state['config']['dia'] = int(value)
            await self.config(msg, state)
        else:
            await msg.reply_text('El valor ingresado no es válido.', reply_markup=botones([('Volver', 'start')]))
        return True
